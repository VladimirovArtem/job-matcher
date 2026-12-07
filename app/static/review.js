{
    const review = document.querySelector("#vacancy-review");
    const file = document.querySelector("#review-file");
    const text = document.querySelector("#review-text");
    const facts = document.querySelector("#review-facts");
    const options = document.querySelector("#review-evidence-options");
    const manual = document.querySelector("#review-manual");
    const notice = document.querySelector("#review-notice");
    const draftNotice = document.querySelector("#review-draft-notice");
    const letter = document.querySelector("#review-letter");
    const requirements = document.querySelector("#requirements-list");
    const headings = [
        ["required", "Обязательные требования"],
        ["preferred", "Будет плюсом"],
        ["unspecified", "Упомянутые навыки"],
    ];

    async function responseBody(response) {
        const data = await response.json();
        if (!response.ok) {
            throw new Error(typeof data.detail === "string" ? data.detail : "Повторите попытку.");
        }
        return data;
    }

    function addFact(value, checked = false) {
        if (!value || facts.children.length >= 12) return false;
        const existing = [...facts.querySelectorAll("input")].find(input => input.value === value);
        if (existing) {
            if (checked) existing.checked = true;
            return false;
        }
        const label = document.createElement("label");
        const checkbox = document.createElement("input");
        checkbox.type = "checkbox";
        checkbox.value = value;
        checkbox.checked = checked;
        label.append(checkbox, value);
        facts.append(label);
        options.hidden = false;
        return true;
    }

    document.querySelector("#review-extract").addEventListener("click", async event => {
        const button = event.currentTarget;
        const pasted = text.value.trim();
        const selected = file.files[0];
        if (!pasted && !selected) {
            notice.textContent = "Выберите PDF или вставьте текст.";
            return;
        }
        button.disabled = true;
        notice.textContent = "Ищем фрагменты опыта…";
        try {
            const response = await fetch("/api/v1/profile/evidence", {
                method: "POST",
                headers: {"Content-Type": pasted ? "text/plain; charset=utf-8" : "application/pdf"},
                body: pasted || selected,
            });
            const {fragments} = await responseBody(response);
            facts.replaceChildren();
            options.hidden = true;
            fragments.forEach(fragment => addFact(fragment));
            text.value = "";
            file.value = "";
            notice.textContent = fragments.length
                ? "Отметьте фрагменты, которые описывают ваш опыт."
                : "Добавьте подходящий фрагмент вручную.";
        } catch (error) {
            notice.textContent = error.message || "Не удалось прочитать исходник.";
        } finally {
            button.disabled = false;
        }
    });

    function addManualFact() {
        const value = manual.value.trim().replace(/\s+/g, " ");
        if (!value) return;
        if (addFact(value, true)) {
            manual.value = "";
            notice.textContent = "Фрагмент добавлен и отмечен.";
        } else {
            notice.textContent = "Этот фрагмент уже есть или список заполнен.";
        }
    }

    document.querySelector("#review-add").addEventListener("click", addManualFact);
    manual.addEventListener("keydown", event => {
        if (event.key === "Enter") addManualFact();
    });

    function renderMatches(items, approved) {
        if (!items.length) return;
        requirements.replaceChildren();
        for (const [priority, label] of headings) {
            const group = items.filter(item => item.priority === priority);
            if (!group.length) continue;
            const heading = document.createElement("h3");
            const list = document.createElement("ul");
            heading.textContent = label;
            for (const item of group) {
                const entry = document.createElement("li");
                const summary = document.createElement("span");
                summary.textContent = item.excerpt;
                entry.append(summary);
                if (!item.evidence_ids.length) {
                    const missing = document.createElement("small");
                    missing.textContent = "Нет подходящего подтверждённого фрагмента";
                    entry.append(missing);
                }
                for (const index of item.evidence_ids) {
                    const quote = document.createElement("blockquote");
                    quote.textContent = approved[index];
                    entry.append(quote);
                }
                list.append(entry);
            }
            requirements.append(heading, list);
        }
    }

    const compare = document.querySelector("#review-compare");
    const generate = document.querySelector("#review-generate");
    async function submit(makeDraft) {
        const target = makeDraft ? draftNotice : notice;
        const approved = [...facts.querySelectorAll("input:checked")].map(input => input.value);
        if (!approved.length) {
            target.textContent = "Отметьте хотя бы один фрагмент опыта.";
            return;
        }
        compare.disabled = true;
        generate.disabled = true;
        target.textContent = makeDraft ? "Готовим черновик…" : "Сопоставляем требования…";
        try {
            const response = await fetch("/api/v1/vacancies/review", {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify({
                    source: review.dataset.source,
                    vacancy_id: review.dataset.vacancyId,
                    facts: approved,
                    generate: makeDraft,
                    language: document.querySelector("#review-language").value,
                }),
            });
            const {requirements: items, draft} = await responseBody(response);
            renderMatches(items, approved);
            if (draft) {
                letter.value = draft.body;
                document.querySelector("#review-draft").hidden = false;
                document.querySelector("#review-letter-method").textContent = draft.method === "local_llm"
                    ? "Черновик собран локальной моделью из отмеченных фрагментов."
                    : "Черновик собран из отмеченных фрагментов по шаблону.";
                target.textContent = "Черновик готов.";
                letter.focus();
            } else {
                target.textContent = "Посмотрите, какие фрагменты связаны с требованиями.";
            }
        } catch (error) {
            target.textContent = error.message || "Не удалось обработать фрагменты.";
        } finally {
            compare.disabled = false;
            generate.disabled = false;
        }
    }
    compare.addEventListener("click", () => submit(false));
    generate.addEventListener("click", () => submit(true));
    document.querySelector("#review-copy").addEventListener("click", async () => {
        try {
            await navigator.clipboard.writeText(letter.value);
            draftNotice.textContent = "Черновик скопирован.";
        } catch {
            letter.focus();
            letter.select();
            draftNotice.textContent = "Черновик выделен. Его можно скопировать вручную.";
        }
    });
}
