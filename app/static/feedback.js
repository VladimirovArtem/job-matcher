const pendingIds = new WeakMap();

async function sendFeedback(card, action, reason = null) {
    const ids = pendingIds.get(card) ?? new Map();
    pendingIds.set(card, ids);
    const key = action + (reason ?? "");
    const actionId = ids.get(key) ?? crypto.randomUUID();
    ids.set(key, actionId);

    const response = await fetch("/api/v1/feedback", {
        method: "POST",
        headers: {"Content-Type": "application/json"},
        keepalive: action === "open",
        body: JSON.stringify({
            action_id: actionId,
            result_id: card.dataset.resultId,
            source: card.dataset.source,
            external_id: card.dataset.externalId,
            action,
            reason,
        }),
    });
    if (!response.ok) throw new Error("Feedback was not saved");
    ids.delete(key);
}

function showFeedback(message) {
    const notice = document.getElementById("feedback-status");
    notice.hidden = false;
    notice.textContent = message;
}

async function updateCard(card, button, action, reason = null) {
    if (card.dataset.busy) return;
    card.dataset.busy = "true";
    button.disabled = true;
    try {
        await sendFeedback(card, action, reason);
        if (action === "dismiss" || action === "restore") {
            const dismissed = action === "dismiss";
            const placeholder = card.querySelector("[data-dismissed]");
            const content = card.querySelector("[data-card-content]");
            placeholder.hidden = !dismissed;
            content.hidden = dismissed;
            const details = content.querySelector("details");
            details.open = false;
            const counter = document.querySelector("[data-visible-count]");
            counter.textContent = Number(counter.textContent) + (dismissed ? -1 : 1);
            (dismissed ? placeholder.querySelector("button") : details.querySelector("summary")).focus();
            showFeedback(dismissed ? "Вакансия скрыта" : "Вакансия снова в выдаче");
        } else if (card.hasAttribute("data-saved-list")) {
            const next = card.nextElementSibling;
            card.remove();
            const empty = document.querySelector("[data-saved-empty]");
            empty.hidden = Boolean(document.querySelector("[data-saved-list]"));
            const fallback = empty.hidden ? document.querySelector("[data-saved-list] button") : empty.querySelector("a");
            (next?.querySelector("button") ?? fallback)?.focus();
            showFeedback("Вакансия убрана из сохранённых");
        } else {
            const saved = action === "save";
            button.dataset.feedbackAction = saved ? "unsave" : "save";
            button.textContent = saved ? "Убрать из сохранённых" : "Сохранить";
            button.classList.toggle("button-selected", saved);
            showFeedback(saved ? "Вакансия сохранена" : "Вакансия убрана из сохранённых");
        }
    } catch {
        showFeedback("Не удалось записать действие. Попробуйте ещё раз.");
    } finally {
        delete card.dataset.busy;
        button.disabled = false;
    }
}

document.addEventListener("click", event => {
    const control = event.target.closest("[data-feedback-action], [data-open-vacancy]");
    if (!control) return;
    const card = control.closest("[data-vacancy]");
    if (!card) return;
    if (control.hasAttribute("data-open-vacancy")) {
        sendFeedback(card, "open").catch(() => {});
    } else {
        updateCard(card, control, control.dataset.feedbackAction);
    }
});

document.addEventListener("submit", event => {
    const form = event.target.closest("[data-dismiss-form]");
    if (!form) return;
    event.preventDefault();
    updateCard(form.closest("[data-vacancy]"), form.querySelector("button"), "dismiss", form.elements.reason.value);
});

document.addEventListener("change", async event => {
    const select = event.target.closest("[data-application-stage]");
    if (!select) return;
    const card = select.closest("[data-vacancy]");
    select.disabled = true;
    try {
        const response = await fetch("/api/v1/applications/status", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({
                source: card.dataset.source,
                external_id: card.dataset.externalId,
                stage: select.value,
            }),
        });
        if (!response.ok) throw new Error();
        select.dataset.currentStage = select.value;
        showFeedback("Этап отклика обновлён.");
    } catch {
        select.value = select.dataset.currentStage;
        showFeedback("Не удалось сохранить этап. Повторите попытку.");
    } finally {
        select.disabled = false;
    }
});
