"""
MCP-сервер (Streamable HTTP) для Claude: один шлях, без сесій і без SSE. Кожен
запит це один JSON-RPC-виклик і одна JSON-відповідь, тож вистачає звичайного WSGI.

Підтримуються версії протоколу з handshake (initialize). Клієнт новішої версії,
отримавши 400 без її власних кодів помилок, сам переходить на initialize.
"""

import json
import logging

from rest_framework import status
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from connector import tools
from connector.authentication import AccessTokenAuthentication, HasAccessToken

logger = logging.getLogger(__name__)

PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18"]  # найновіша перша
ALLOWED_ORIGINS = {"https://claude.ai", "https://claude.com"}

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602


class RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def error_response(code: int, message: str, request_id=None, http_status=status.HTTP_400_BAD_REQUEST) -> Response:
    return Response(
        {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}, status=http_status
    )


def initialize(params: dict) -> dict:
    requested = params.get("protocolVersion")
    return {
        "protocolVersion": requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
        "capabilities": {"tools": {}},
        "serverInfo": {"name": "ownbudget", "title": "OwnBudget", "version": "1.0.0"},
        "instructions": tools.INSTRUCTIONS,
    }


def call_tool(params: dict) -> dict:
    tool = tools.TOOLS.get(params.get("name")) if isinstance(params.get("name"), str) else None
    if tool is None:
        raise RpcError(INVALID_PARAMS, f"Unknown tool: {params.get('name')}")
    try:
        result = tool.call(params.get("arguments") or {})
    except tools.ToolError as error:
        # Помилку в аргументах бачить модель і може виправити сама.
        return {"content": [{"type": "text", "text": str(error)}], "isError": True}
    except Exception:
        logger.exception("MCP tool %s failed", tool.name)
        return {"content": [{"type": "text", "text": "Внутрішня помилка сервера."}], "isError": True}
    text = json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
    return {"content": [{"type": "text", "text": text}], "isError": False}


METHODS = {
    "initialize": initialize,
    "ping": lambda params: {},
    "tools/list": lambda params: {"tools": [tool.describe() for tool in tools.TOOLS.values()]},
    "tools/call": call_tool,
}


class McpView(APIView):
    authentication_classes = [AccessTokenAuthentication]
    permission_classes = [HasAccessToken]
    parser_classes = [JSONParser]
    renderer_classes = [JSONRenderer]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "mcp"

    def post(self, request):
        origin = request.headers.get("Origin")
        if origin and origin not in ALLOWED_ORIGINS and origin != f"{request.scheme}://{request.get_host()}":
            return error_response(INVALID_REQUEST, "Origin not allowed", http_status=status.HTTP_403_FORBIDDEN)

        try:
            message = request.data
        except ParseError:
            return error_response(PARSE_ERROR, "Parse error")
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return error_response(INVALID_REQUEST, "Expected a single JSON-RPC 2.0 message")

        request_id, method = message.get("id"), message.get("method")
        version = request.headers.get("MCP-Protocol-Version")
        if version and version not in PROTOCOL_VERSIONS and method != "initialize":
            supported = ", ".join(PROTOCOL_VERSIONS)
            return error_response(INVALID_REQUEST, f"Unsupported protocol version, use: {supported}", request_id)
        if "id" not in message:
            # Сповіщення (notifications/initialized тощо): відповіді не потребують.
            return Response(status=status.HTTP_202_ACCEPTED)

        params = message.get("params") or {}
        try:
            if not isinstance(method, str) or not isinstance(params, dict):
                raise RpcError(INVALID_REQUEST, "Invalid request")
            handler = METHODS.get(method)
            if handler is None:
                raise RpcError(METHOD_NOT_FOUND, f"Method not found: {method}")
            result = handler(params)
        except RpcError as error:
            return error_response(error.code, str(error), request_id, http_status=status.HTTP_200_OK)
        return Response({"jsonrpc": "2.0", "id": request_id, "result": result})
