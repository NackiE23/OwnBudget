// Огляд місяців: сторінка місяця (панель) і таблиця року. Спільне: формули в
// полях, підказка сум з OwnExpenses, вікно записів доходів, Savings і Notes.
// Події делеговано на document, бо панель місяця перемальовується після збережень.
(function () {
    // Клавіатура телефона зменшує лише видиму частину екрана, а не сторінку.
    // Передаємо її межі в CSS, щоб вікна лишались по центру над клавіатурою.
    (function () {
        const view = window.visualViewport;
        if (!view) return;
        const style = document.documentElement.style;
        function sync() {
            // Під час наближення пальцями вікна не рухаємо.
            if (view.scale > 1.01) return;
            style.setProperty("--overview-view-top", view.offsetTop + "px");
            style.setProperty("--overview-view-height", view.height + "px");
        }
        view.addEventListener("resize", sync);
        view.addEventListener("scroll", sync);
        sync();
    })();

    // Той самий набір, що й на сервері: числа, + - * /, дужки. Без eval.
    function evaluate(text) {
        const source = text.trim().replace(/^=/, "").replace(/[\s ]/g, "").replace(/,/g, ".");
        let position = 0;
        function number() {
            const match = /^\d+(\.\d+)?/.exec(source.slice(position));
            if (!match) throw new Error();
            position += match[0].length;
            return parseFloat(match[0]);
        }
        function factor() {
            if (source[position] === "-") { position++; return -factor(); }
            if (source[position] === "(") {
                position++;
                const value = sum();
                if (source[position] !== ")") throw new Error();
                position++;
                return value;
            }
            return number();
        }
        function product() {
            let value = factor();
            while (source[position] === "*" || source[position] === "/") {
                const operator = source[position++];
                const right = factor();
                value = operator === "*" ? value * right : value / right;
            }
            return value;
        }
        function sum() {
            let value = product();
            while (source[position] === "+" || source[position] === "-") {
                const operator = source[position++];
                const right = product();
                value = operator === "+" ? value + right : value - right;
            }
            return value;
        }
        const value = sum();
        if (position !== source.length || !isFinite(value)) throw new Error();
        return value;
    }

    function money(value) {
        const [whole, cents] = value.toFixed(2).split(".");
        return whole.replace(/\B(?=(\d{3})+(?!\d))/g, " ") + "." + cents;
    }

    // Під полем: у комірці таблиці або в полі вікна.
    function resultOf(input) {
        return input.closest("td, .overview-field").querySelector(".overview-result");
    }

    function showResult(input) {
        const result = resultOf(input);
        const text = input.value.trim();
        const isFormula = /[-+*/()]/.test(text.replace(/^[-=]/, ""));
        result.classList.remove("is-error");
        if (!isFormula) {
            result.textContent = "";
            return;
        }
        try {
            result.textContent = "= " + money(evaluate(text));
        } catch (error) {
            result.textContent = "помилка у формулі";
            result.classList.add("is-error");
        }
    }

    document.querySelectorAll("input[data-formula]").forEach(showResult);
    document.addEventListener("input", (event) => {
        if (event.target.matches("input[data-formula]")) showResult(event.target);
    });

    function csrfToken() {
        return document.querySelector("input[name=csrfmiddlewaretoken]")?.value || "";
    }

    // --- панель місяця --------------------------------------------------
    // Після кожного збереження сервер повертає нову панель і рядок місяця в списку.
    const toasts = document.getElementById("ob-toasts");

    function toast(text) {
        if (!toasts || !text) return;
        const item = document.createElement("div");
        item.className = "ob-toast";
        item.textContent = text;
        toasts.append(item);
        setTimeout(() => item.remove(), 6000);
    }

    function applyPanel(payload) {
        const panel = document.getElementById("ob-panel");
        if (panel && payload.panel) panel.outerHTML = payload.panel;
        if (payload.item) {
            const item = document.querySelector(".ob-month-item.is-selected");
            if (item) item.outerHTML = payload.item;
        }
        (payload.messages || []).forEach(toast);
    }

    async function post(url, data) {
        const response = await fetch(url, {
            method: "POST",
            body: data,
            headers: { "X-Requested-With": "XMLHttpRequest" },
            credentials: "same-origin",
        });
        const payload = await response.json().catch(() => ({ errors: ["Сервер відповів з помилкою (" + response.status + ")."] }));
        return { ok: response.ok, payload };
    }

    // Підсвітка рядка й стовпця під курсором: межі комірок у таблиці ледь видно.
    const table = document.querySelector(".overview-table");
    if (table) {
        const body = table.tBodies[0];
        let hovered = null;
        function clearHover() {
            if (!hovered) return;
            hovered.parentElement.classList.remove("is-hover-row");
            body.querySelectorAll(".is-hover-col").forEach((cell) => cell.classList.remove("is-hover-col"));
            hovered = null;
        }
        body.addEventListener("mouseover", (event) => {
            const cell = event.target.closest("td, th");
            if (!cell || cell === hovered || !body.contains(cell)) return;
            clearHover();
            hovered = cell;
            cell.parentElement.classList.add("is-hover-row");
            if (cell.tagName === "TD") {
                for (const row of body.rows) row.cells[cell.cellIndex]?.classList.add("is-hover-col");
            }
        });
        body.addEventListener("mouseleave", clearHover);
    }

    // --- підказка сум з OwnExpenses ------------------------------
    // Категорії телефона не прив'язані до категорій бюджету: людина сама
    // обирає, які витрати місяця скласти в поле. Обране вписується в поле
    // (формулою, якщо доданків кілька), а зберігає кнопка «Зберегти».
    (function () {
        const dataScript = document.getElementById("expense-suggestions");
        const suggestDialog = document.getElementById("suggest-dialog");
        if (!dataScript || !suggestDialog) return;
        const months = JSON.parse(dataScript.textContent);
        const list = suggestDialog.querySelector("[data-suggest-list]");
        const sumOutput = suggestDialog.querySelector("[data-suggest-sum]");
        const formulaOutput = suggestDialog.querySelector("[data-suggest-formula]");
        const insert = suggestDialog.querySelector("[data-suggest-insert]");
        // Що вже вставлено в поля місяця на цій сторінці: monthPk → поле → {label, keys}.
        const used = {};
        let current = null;

        const cents = (amount) => Math.round(parseFloat(amount) * 100);
        const fromCents = (value) => money(value / 100);
        // Число для поля без зайвих нулів, як на сервері: 1200, 99.5.
        const plain = (value) => String(value / 100);

        // З чого складається сума категорії: її підкатегорії або вона сама.
        function leaves(group) {
            return group.children.length ? group.children : [group];
        }

        function usedElsewhere(key) {
            const fields = used[current.month] || {};
            return Object.entries(fields)
                .filter(([field, entry]) => field !== current.field && entry.keys.includes(key))
                .map(([, entry]) => entry.label);
        }

        function item(total, isChild) {
            const label = document.createElement("label");
            label.className = "overview-suggest-item" + (isChild ? " is-child" : "");
            const box = document.createElement("input");
            box.type = "checkbox";
            const name = document.createElement("span");
            name.className = "overview-suggest-name";
            name.textContent = total.name;
            label.append(box, name);
            const places = usedElsewhere(total.key);
            if (places.length) {
                const tag = document.createElement("span");
                tag.className = "overview-suggest-used";
                tag.textContent = "→ " + places.join(", ");
                tag.title = "Уже вставлено в інше поле цього місяця";
                label.append(tag);
            }
            const amount = document.createElement("span");
            amount.className = "overview-suggest-amount";
            amount.textContent = fromCents(cents(total.amount));
            label.append(amount);
            return { label, box };
        }

        function render(selected) {
            list.replaceChildren();
            current.groups = current.data.groups.map((group) => {
                const parent = item(group, false);
                list.append(parent.label);
                const children = group.children.map((child) => {
                    const row = item(child, true);
                    list.append(row.label);
                    return { total: child, box: row.box };
                });
                const parts = children.length ? children : [{ total: group, box: parent.box }];
                parts.forEach(({ total, box }) => { box.checked = selected.has(total.key); });
                if (children.length) {
                    parent.box.addEventListener("change", () => {
                        children.forEach(({ box }) => { box.checked = parent.box.checked; });
                        update();
                    });
                    children.forEach(({ box }) => box.addEventListener("change", update));
                } else {
                    parent.box.addEventListener("change", update);
                }
                return { group, parent: parent.box, parts };
            });
            update();
        }

        // Доданки: уся категорія однією сумою, якщо обрано всі її підкатегорії.
        function terms() {
            const result = [];
            current.groups.forEach(({ group, parent, parts }) => {
                const chosen = parts.filter(({ box }) => box.checked);
                if (group.children.length) {
                    parent.checked = chosen.length === parts.length;
                    parent.indeterminate = chosen.length > 0 && chosen.length < parts.length;
                }
                if (!chosen.length) return;
                if (chosen.length === parts.length) {
                    result.push({ cents: cents(group.amount), keys: parts.map(({ total }) => total.key) });
                } else {
                    chosen.forEach(({ total }) => result.push({ cents: cents(total.amount), keys: [total.key] }));
                }
            });
            return result;
        }

        function update() {
            const chosen = terms();
            const total = chosen.reduce((sum, term) => sum + term.cents, 0);
            // Total expenses зберігає лише результат, тож туди одразу число.
            let formula = "";
            if (chosen.length > 1 && !current.isTotal) formula = "=" + chosen.map((term) => plain(term.cents)).join("+");
            else if (chosen.length) formula = plain(total);
            sumOutput.textContent = chosen.length ? fromCents(total) + " з " + fromCents(cents(current.data.total)) : "нічого";
            formulaOutput.textContent = formula || "—";
            insert.disabled = !chosen.length;
            insert.classList.toggle("opacity-50", !chosen.length);
            current.formula = formula;
            current.keys = chosen.flatMap((term) => term.keys);
        }

        function open(button) {
            const month = button.dataset.suggest;
            const data = months[month];
            if (!data) return;
            current = {
                month,
                data,
                button,
                input: button.parentElement.querySelector("input"),
                field: button.dataset.suggestField,
                label: button.dataset.suggestLabel,
            };
            const isTotal = current.isTotal = current.field === "total_expenses";
            suggestDialog.querySelector("[data-suggest-title]").textContent = current.label + " · " + data.label;
            suggestDialog.querySelector("[data-suggest-intro]").textContent =
                "Витрати OwnExpenses за " + data.label + ": " + fromCents(cents(data.total)) + ". " +
                (isTotal ? "Обрано всі." : "Оберіть категорії, що належать до цього поля.") +
                " Сума підставиться в поле, а збереже її кнопка «Зберегти».";
            const previous = (used[month] || {})[current.field];
            let selected = new Set();
            if (previous) selected = new Set(previous.keys);
            else if (isTotal) selected = new Set(data.groups.flatMap((group) => leaves(group).map((leaf) => leaf.key)));
            render(selected);
            suggestDialog.showModal();
            (list.querySelector("input:checked") || list.querySelector("input"))?.focus();
        }

        function setAll(checked) {
            current.groups.forEach(({ parts }) => parts.forEach(({ box }) => { box.checked = checked; }));
            update();
        }

        suggestDialog.querySelector("[data-suggest-all]").addEventListener("click", () => setAll(true));
        suggestDialog.querySelector("[data-suggest-none]").addEventListener("click", () => setAll(false));
        suggestDialog.querySelector("[data-suggest-cancel]").addEventListener("click", () => suggestDialog.close());
        suggestDialog.querySelector("form").addEventListener("submit", (event) => {
            event.preventDefault();
            if (!current.formula) return;
            current.input.value = current.formula;
            current.input.dispatchEvent(new Event("input", { bubbles: true }));
            used[current.month] = used[current.month] || {};
            used[current.month][current.field] = { label: current.label.replace(/: Як Є$/, ""), keys: current.keys };
            current.button.classList.add("is-used", "text-primary-600", "dark:text-primary-500");
            current.button.title = "Вставлено з OwnExpenses. Натисніть, щоб змінити вибір.";
            suggestDialog.close();
            current.input.focus();
        });

        document.addEventListener("click", (event) => {
            const button = event.target.closest("[data-suggest]");
            if (button) open(button);
        });
    })();

    // --- вікно сум панелі -------------------------------------------
    // Поля вікна описує JSON у data-edit плитки: ім'я поля форми, підпис,
    // значення. Збереження відправляє лише ці поля, решта місяця не змінюється.
    (function () {
        const fieldDialog = document.getElementById("field-dialog");
        if (!fieldDialog) return;
        const fieldForm = fieldDialog.querySelector("form");
        const list = fieldDialog.querySelector("[data-field-list]");
        const fieldErrors = fieldDialog.querySelector("[data-field-errors]");
        const save = fieldDialog.querySelector("[data-field-save]");
        const inputClasses = fieldDialog.dataset.inputClasses || "";
        let url = "";

        function element(tag, props, children) {
            const node = Object.assign(document.createElement(tag), props || {});
            (children || []).forEach((child) => child && node.append(child));
            return node;
        }

        function buildField(spec, index, monthPk) {
            const id = "field-input-" + index;
            const wrap = element("div", { className: "overview-field" });
            wrap.append(element("label", { htmlFor: id, textContent: spec.label }));
            if (spec.kind === "note") {
                wrap.append(element("p", { className: "ob-field-note", textContent: spec.value }));
                return wrap;
            }
            let input;
            if (spec.kind === "text") {
                input = element("textarea", { id, name: spec.name, rows: 3, className: inputClasses, value: spec.value || "" });
                if (spec.maxlength) input.maxLength = spec.maxlength;
                wrap.append(input);
            } else {
                input = element("input", { id, name: spec.name, type: "text", inputMode: "decimal", autocomplete: "off", className: "overview-input " + inputClasses, value: spec.value || "" });
                input.dataset.formula = "";
                const row = element("div", { className: "overview-input-wrap" }, [input]);
                if (spec.suggest) {
                    const button = element("button", { type: "button", className: "overview-icon-button overview-suggest-button", title: "Підказати суму з витрат OwnExpenses" });
                    button.setAttribute("aria-label", "Підказати суму з витрат OwnExpenses");
                    button.dataset.suggest = monthPk;
                    button.dataset.suggestField = spec.name;
                    button.dataset.suggestLabel = spec.suggest_label || spec.label;
                    button.append(element("span", { className: "material-symbols-outlined", textContent: "playlist_add_check" }));
                    row.append(button);
                }
                wrap.append(row, element("div", { className: "overview-result" }));
            }
            if (spec.hint) wrap.append(element("p", { className: "ob-field-note", textContent: spec.hint }));
            return wrap;
        }

        function open(tile) {
            const panel = tile.closest("#ob-panel");
            const spec = JSON.parse(tile.dataset.edit);
            url = panel.dataset.fieldUrl;
            fieldDialog.querySelector("[data-field-title]").textContent = spec.title;
            fieldErrors.textContent = "";
            list.replaceChildren(...spec.fields.map((field, index) => buildField(field, index, panel.dataset.month)));
            list.querySelectorAll("input[data-formula]").forEach(showResult);
            fieldDialog.showModal();
            list.querySelector("input, textarea")?.focus();
        }

        document.addEventListener("click", (event) => {
            const tile = event.target.closest("[data-edit]");
            if (tile && tile.dataset.edit) open(tile);
        });
        fieldDialog.querySelector("[data-field-cancel]").addEventListener("click", () => fieldDialog.close());
        // Клік по затемненню поза вікном закриває його.
        fieldDialog.addEventListener("click", (event) => { if (event.target === fieldDialog) fieldDialog.close(); });

        fieldForm.addEventListener("submit", async (event) => {
            event.preventDefault();
            fieldErrors.textContent = "";
            const broken = [...list.querySelectorAll("input[data-formula]")].find((input) => resultOf(input).classList.contains("is-error"));
            if (broken) {
                fieldErrors.textContent = broken.closest(".overview-field").querySelector("label").textContent + ": помилка у формулі.";
                broken.focus();
                return;
            }
            const data = new FormData(fieldForm);
            save.disabled = true;
            try {
                const { ok, payload } = await post(url, data);
                if (!ok) {
                    fieldErrors.textContent = (payload.errors || ["Не вдалося зберегти."]).join(" ");
                    return;
                }
                applyPanel(payload);
                fieldDialog.close();
            } catch (error) {
                fieldErrors.textContent = "Немає зв'язку із сервером. Спробуйте ще раз.";
            } finally {
                save.disabled = false;
            }
        });
    })();

    // --- перемикання місяців на телефоні ------------------------------
    (function () {
        const page = document.querySelector("[data-ob-page]");
        if (!page) return;
        // Свайп убік по панелі: вліво новіший місяць, вправо старіший.
        let start = null;
        page.addEventListener("touchstart", (event) => {
            if (event.touches.length !== 1 || event.target.closest("input, textarea, select, dialog")) { start = null; return; }
            start = { x: event.touches[0].clientX, y: event.touches[0].clientY };
        }, { passive: true });
        page.addEventListener("touchend", (event) => {
            if (!start) return;
            const dx = event.changedTouches[0].clientX - start.x;
            const dy = event.changedTouches[0].clientY - start.y;
            start = null;
            if (Math.abs(dx) < 70 || Math.abs(dx) < Math.abs(dy) * 1.5) return;
            const link = document.querySelector(dx < 0 ? "[data-ob-newer]" : "[data-ob-older]");
            if (link) window.location.href = link.href;
        }, { passive: true });

        // Назва місяця на телефоні відкриває список місяців року.
        const toggle = document.querySelector("[data-ob-months-toggle]");
        const months = document.querySelector(".ob-months");
        toggle?.addEventListener("click", () => {
            const open = months.classList.toggle("is-open");
            toggle.setAttribute("aria-expanded", String(open));
        });
    })();

    // --- записи доходів, Savings і Notes ---------------------------
    const dialog = document.getElementById("entry-dialog");
    if (!dialog) return;
    const form = document.getElementById("entry-form");
    const title = dialog.querySelector("[data-dialog-title]");
    const formStep = dialog.querySelector('[data-step="form"]');
    const confirmStep = dialog.querySelector('[data-step="confirm"]');
    const errors = dialog.querySelector("[data-errors]");
    const submit = dialog.querySelector("[data-dialog-submit]");
    const back = dialog.querySelector("[data-dialog-back]");
    const destinations = document.getElementById("entry-destinations");
    const fields = {
        amount: form.elements.amount,
        currency: form.elements.currency,
        destination: form.elements.destination,
        note: form.elements.note,
        text: form.elements.text,
    };
    let state = null;

    const titles = { add: "новий запис", edit: "редагування запису", delete: "видалення запису" };

    function showStep(step) {
        const confirming = step === "confirm";
        formStep.hidden = confirming;
        confirmStep.hidden = !confirming;
        back.hidden = !(confirming && state.action === "edit");
        submit.classList.toggle("overview-danger", state.action === "delete");
        submit.classList.toggle("bg-primary-600", state.action !== "delete");
        if (state.action === "add") submit.textContent = "Додати";
        else if (state.action === "delete") submit.textContent = "Видалити";
        else submit.textContent = confirming ? "Так, зберегти" : "Далі";
        state.step = step;
    }

    // Як запис виглядатиме після збереження: для підтвердження редагування.
    function preview() {
        const symbols = { USD: ["$", ""], EUR: ["€", ""], PLN: ["", "zl"], USDT: ["", " USDT"], UAH: ["", ""] };
        if (state.type === "notes") return fields.text.value.split(/\s+/).join(" ").trim();
        let amount = fields.amount.value.trim();
        try { amount = money(evaluate(amount)); } catch (error) { /* лишаємо як введено */ }
        if (state.type === "savings") {
            const [prefix, suffix] = symbols[fields.currency.value] || ["", ""];
            amount = prefix + amount + suffix;
            const text = [fields.destination.value.trim(), fields.note.value.trim()].filter(Boolean).join(" · ");
            return [amount, text].filter(Boolean).join(" ");
        }
        return [amount, fields.note.value.trim()].filter(Boolean).join(" ");
    }

    function open(action, cell, button) {
        const values = button && button.dataset.values ? JSON.parse(button.dataset.values) : {};
        state = {
            action,
            cell,
            type: cell.dataset.entryType,
            entry: button ? button.dataset.entry : "",
            summary: button ? button.dataset.summary : "",
            original: values.text || "",
        };
        title.textContent = cell.dataset.label + ": " + titles[action];
        errors.textContent = "";
        form.reset();
        dialog.querySelectorAll("[data-for]").forEach((group) => {
            const visible = group.dataset.for.split(" ").includes(state.type);
            group.hidden = !visible;
            group.querySelectorAll("input, select, textarea").forEach((field) => { field.disabled = !visible; });
        });
        Object.entries(fields).forEach(([name, field]) => {
            if (name in values) field.value = values[name];
        });
        if (!fields.currency.value) fields.currency.value = "UAH";
        showResult(fields.amount);

        if (action === "delete") {
            dialog.querySelector("[data-confirm-question]").textContent = "Видалити цей запис? Його не можна буде відновити.";
            dialog.querySelector("[data-compare-before-label]").textContent = "Запис";
            dialog.querySelector("[data-compare-before]").textContent = state.summary;
            dialog.querySelector("[data-compare-after-label]").hidden = true;
            dialog.querySelector("[data-compare-after]").hidden = true;
            showStep("confirm");
        } else {
            showStep("form");
        }
        dialog.showModal();
        if (action !== "delete") {
            const first = [...formStep.querySelectorAll("input, textarea")].find((field) => !field.disabled);
            first?.focus();
        } else {
            submit.focus();
        }
    }

    function validate() {
        const required = [...formStep.querySelectorAll("[required]")].find((field) => !field.disabled && !field.value.trim());
        if (required) {
            errors.textContent = state.type === "notes" ? "Нотатка порожня." : "Вкажіть суму.";
            required.focus();
            return false;
        }
        if (resultOf(fields.amount).classList.contains("is-error") && !fields.amount.disabled) {
            errors.textContent = "Сума: помилка у формулі.";
            fields.amount.focus();
            return false;
        }
        return true;
    }

    async function send() {
        const data = new FormData(form);
        data.set("action", state.action);
        data.set("entry", state.entry);
        data.set("original", state.original);
        submit.disabled = true;
        // Панель місяця перемальовується цілком: міняються й підсумки над списком.
        if (state.cell.dataset.layout) data.set("layout", state.cell.dataset.layout);
        try {
            const { ok, payload } = await post(state.cell.dataset.url, data);
            if (!ok) {
                errors.textContent = (payload.errors || ["Не вдалося зберегти."]).join(" ");
                if (state.action === "edit") showStep("form");
                return;
            }
            if (payload.panel) applyPanel(payload);
            else state.cell.innerHTML = payload.html;
            const destination = fields.destination.value.trim();
            if (state.type === "savings" && destination && ![...destinations.options].some((option) => option.value.toLowerCase() === destination.toLowerCase())) {
                destinations.append(new Option(destination, destination));
            }
            dialog.close();
        } catch (error) {
            errors.textContent = "Немає зв'язку із сервером. Спробуйте ще раз.";
        } finally {
            submit.disabled = false;
        }
    }

    form.addEventListener("submit", (event) => {
        event.preventDefault();
        errors.textContent = "";
        if (state.action === "edit" && state.step === "form") {
            if (!validate()) return;
            dialog.querySelector("[data-confirm-question]").textContent = "Зберегти зміни в записі?";
            dialog.querySelector("[data-compare-before-label]").textContent = "Було";
            dialog.querySelector("[data-compare-before]").textContent = state.summary;
            dialog.querySelector("[data-compare-after-label]").hidden = false;
            dialog.querySelector("[data-compare-after]").hidden = false;
            dialog.querySelector("[data-compare-after]").textContent = preview();
            showStep("confirm");
            submit.focus();
            return;
        }
        if (state.action !== "delete" && !validate()) return;
        send();
    });
    // Нотатка однорядкова (кожен рядок Notes окремий запис), тож Enter зберігає.
    fields.text.addEventListener("keydown", (event) => {
        if (event.key === "Enter" && !event.shiftKey) {
            event.preventDefault();
            form.requestSubmit();
        }
    });
    back.addEventListener("click", () => { errors.textContent = ""; showStep("form"); });
    dialog.querySelector("[data-dialog-cancel]").addEventListener("click", () => dialog.close());

    document.addEventListener("click", (event) => {
        const button = event.target.closest("[data-entry-action]");
        if (!button) return;
        // Кнопка всередині списку або в меню «+» з посиланням на список.
        const cell = button.closest("[data-url][data-entry-type]") || document.getElementById(button.dataset.entryTarget || "");
        if (!cell || !cell.dataset.url) return;
        button.closest("details")?.removeAttribute("open");
        open(button.dataset.entryAction, cell, button.dataset.entryAction === "add" ? null : button);
    });
})();
