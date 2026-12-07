const profilePanel = document.getElementById("profile-assist");
const profileSource = document.getElementById("profile-source");
const profileFile = document.getElementById("profile-file");
const profileText = document.getElementById("profile-text");
const profileFind = document.getElementById("profile-find");
const profileNotice = document.getElementById("profile-notice");
const profileSuggestions = document.getElementById("profile-suggestions");
const profileOptions = document.getElementById("profile-skill-options");
const internshipProfile = profilePanel.hasAttribute("data-internship");
const profileFacts = document.getElementById("profile-facts");
const profileFactOptions = document.getElementById("profile-fact-options");
const docxType = "application/vnd.openxmlformats-officedocument.wordprocessingml.document";

function clearSuggestions() {
    profileSuggestions.hidden = true;
    profileOptions.replaceChildren();
    if (profileFacts) {
        profileFacts.hidden = true;
        profileFactOptions.replaceChildren();
    }
    profileNotice.textContent = "";
}

function factOption(fact, selected = false) {
    const label = document.createElement("label");
    label.className = "check";
    const input = document.createElement("input");
    input.type = "checkbox";
    input.value = fact;
    if (selected) {
        input.name = "facts";
        input.checked = true;
    }
    const text = document.createElement("span");
    text.textContent = fact;
    label.append(input, text);
    return label;
}

profileSource.addEventListener("change", () => {
    const isFile = profileSource.value === "file";
    document.getElementById("profile-file-field").hidden = !isFile;
    document.getElementById("profile-text-field").hidden = isFile;
    clearSuggestions();
});

profileFind.addEventListener("click", async () => {
    clearSuggestions();
    const isFile = profileSource.value === "file";
    const body = isFile ? profileFile.files[0] : profileText.value.trim();
    if (!body) {
        profileNotice.textContent = isFile ? "Выберите файл резюме." : "Вставьте текст.";
        return;
    }
    const isDocx = isFile && internshipProfile && (body.type === docxType || /\.docx$/i.test(body.name));
    const contentType = isFile ? (isDocx ? docxType : "application/pdf") : "text/plain; charset=utf-8";
    profileNotice.textContent = "Ищем навыки…";
    profilePanel.setAttribute("aria-busy", "true");
    const controls = [profileSource, profileFile, profileText, profileFind];
    for (const control of controls) control.disabled = true;

    try {
        const path = internshipProfile ? "/api/v1/profile/internship" : "/api/v1/profile/skills";
        const response = await fetch(path, {
            method: "POST",
            headers: {"Content-Type": contentType},
            body,
        });
        const result = await response.json();
        if (!response.ok) {
            profileNotice.textContent = typeof result.detail === "string"
                ? result.detail : "Не удалось найти навыки. Попробуйте ещё раз.";
            return;
        }
        profileFile.value = "";
        profileText.value = "";
        const fragments = result.fragments ?? [];
        if (!result.skills.length && !fragments.length) {
            profileNotice.textContent = "Знакомых навыков не найдено. Их можно выбрать вручную ниже.";
            return;
        }

        for (const skill of result.skills) {
            const label = document.createElement("label");
            label.className = "skill";
            const input = document.createElement("input");
            input.type = "checkbox";
            input.value = skill.id;
            input.checked = true;
            const name = document.createElement("span");
            name.textContent = skill.label;
            label.append(input, name);
            profileOptions.append(label);
        }
        if (profileFacts && fragments.length) {
            profileFactOptions.append(...fragments.map((fact) => factOption(fact)));
            profileFacts.hidden = false;
        }
        profileNotice.textContent = "";
        profileSuggestions.hidden = false;
        profileSuggestions.querySelector("input").focus();
    } catch {
        profileNotice.textContent = "Не удалось найти навыки. Попробуйте ещё раз.";
    } finally {
        profilePanel.removeAttribute("aria-busy");
        for (const control of controls) control.disabled = false;
    }
});

document.getElementById("profile-apply").addEventListener("click", () => {
    const keys = new Set(Array.from(profileOptions.querySelectorAll("input:checked"), (input) => input.value));
    const facts = profileFactOptions
        ? Array.from(profileFactOptions.querySelectorAll("input:checked"), (input) => input.value)
        : [];
    if (!keys.size && !facts.length) {
        profileNotice.textContent = internshipProfile ? "Отметьте навык или фрагмент." : "Отметьте хотя бы один навык.";
        return;
    }
    for (const skill of document.querySelectorAll('input[name="skills"]')) {
        if (internshipProfile || keys.has(skill.value)) skill.checked = keys.has(skill.value);
    }
    if (internshipProfile) {
        if (keys.size) document.getElementById("internship-skill-list").open = true;
        document.getElementById("profile-selected-options").replaceChildren(
            ...facts.map((fact) => factOption(fact, true)),
        );
        document.getElementById("profile-selected-facts").hidden = !facts.length;
    }
    clearSuggestions();
    profileNotice.textContent = internshipProfile
        ? "Выбранное добавлено. Нажмите «Подобрать стажировки»."
        : "Навыки добавлены. Нажмите «Подобрать вакансии».";
    profileFind.focus();
});
