import datetime

from django.contrib.auth.models import AnonymousUser
from django.utils import timezone
from rest_framework import authentication, exceptions, permissions

from connector.models import AccessToken
from expenses.api.authentication import hash_token

# Час останнього запиту потрібен лише для адмінки: частіше писати його в базу немає сенсу.
LAST_USED_STEP = datetime.timedelta(minutes=1)


class AccessTokenAuthentication(authentication.BaseAuthentication):
    """Заголовок «Authorization: Bearer <токен>». Токени телефонів і сесія адмінки тут не діють."""

    keyword = "Bearer"

    def authenticate(self, request):
        header = authentication.get_authorization_header(request).decode(errors="replace").split()
        if not header or header[0].lower() != self.keyword.lower():
            return None
        if len(header) != 2:
            raise exceptions.AuthenticationFailed("Очікується «Authorization: Bearer <токен>».")
        token = AccessToken.objects.filter(token_hash=hash_token(header[1]), is_active=True).first()
        if token is None:
            raise exceptions.AuthenticationFailed("Невідомий або вимкнений токен.")
        now = timezone.now()
        if token.last_used_at is None or now - token.last_used_at > LAST_USED_STEP:
            AccessToken.objects.filter(pk=token.pk).update(last_used_at=now)
        return AnonymousUser(), token

    def authenticate_header(self, request) -> str:
        return self.keyword


class HasAccessToken(permissions.BasePermission):
    def has_permission(self, request, view) -> bool:
        return isinstance(request.auth, AccessToken)
