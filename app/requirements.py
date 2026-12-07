import re
from typing import Literal

from pydantic import BaseModel

from app.catalog import Vacancy
from app.matching import search_terms
from app.skills import INTERNSHIP_SKILL_LABELS, SKILL_LABELS, mentioned_skills

Priority = Literal["required", "preferred", "unspecified"]
MAX_FACTS = 12
MAX_FACT_LENGTH = 420
MAX_REQUIREMENTS = 18

SECTION = re.compile(
    r"^(?P<header>обязательные требования|требования(?: к кандидату)?|что мы жд[её]м"
    r"|что нужно(?: знать| уметь)?|квалификация|что важно|мы ожидаем(?:, что (?:ты|вы))?"
    r"|must[ -]?haves?|minimum qualifications|required (?:skills|qualifications|experience)"
    r"|(?:job |basic )?requirements|qualifications|what (?:you(?:'ll| will) need|we(?:'re| are) looking for)"
    r"|желательные требования|будет(?: большим)? плюсом|преимуществом будет|желательно"
    r"|nice[ -]to[ -]haves?|preferred (?:skills|qualifications|experience)|bonus points"
    r"|обязанности|задачи|условия|мы предлагаем|(?:вам|тебе) предстоит"
    r"|чем (?:(?:вам|тебе) )?предстоит заниматься"
    r"|(?:key )?responsibilities|(?:what )?you(?:['’]ll| will) (?:do|be doing)"
    r"|what we offer|what(?:['’]s| is) in it for you|why (?:join us|work with us)"
    r"|(?:perks and )?benefits|about us|about the (?:job|role)|how to apply)"
    r"\s*(?::\s*(?P<first>.*))?$",
    re.IGNORECASE,
)
PREFERRED = re.compile(
    r"желатель|плюсом|преимуществ|необязатель|не обязател|не требуетс|"
    r"\bpreferred\b|\bnice[ -]to[ -]have\b|\ba plus\b|\bbonus\b|\bnot required\b",
    re.IGNORECASE,
)
REQUIRED = re.compile(
    r"обязатель|необходим|не менее|не меньше|требуется|"
    r"\bmust\b|\brequired\b|\bminimum\b|\bat least\b",
    re.IGNORECASE,
)
OTHER_SECTIONS = re.compile(
    r"обязанности|задачи|условия|мы предлагаем|предстоит|"
    r"responsibilities|what we offer|you(?:['’]ll| will) (?:do|be doing)"
    r"|in it for you|why (?:join us|work with us)|benefits|about |how to apply",
    re.IGNORECASE,
)
DUTY_PREFIX = re.compile(
    r"^[\s•·●*\-–—]+|^\d{1,2}[.)]\s+",
)
CONTACT = re.compile(
    r"https?://\S+|[\w.+-]+@[\w.-]+\.[a-z]{2,}|\+?\d(?:[ \-().]*\d){9,}",
    re.IGNORECASE,
)
PROFILE_CLAUSE = re.compile(
    r";\s*|\s+(?:но|зато|but|however)\b[\s,]*"
    r"|,\s*(?=(?:есть|пишу|делал[аи]?|сделал[аи]?|использую|built|used)\b)",
    re.IGNORECASE,
)
UNASSERTED_EXPERIENCE = re.compile(
    r"\b(?:не\s+(?:знаю|владею|работал[аи]?|использовал[аи]?|изучал[аи]?|знаком[аы]?)"
    r"|(?:нет|без)(?:\s+(?:коммерческого|практического|рабочего|реального))*\s+опыта"
    r"|(?:планирую|хочу)\s+(?:освоить|изучить)"
    r"|no(?:\s+(?:professional|practical|hands-on))*\s+experience"
    r"|never\s+(?:used|worked)|not\s+familiar"
    r"|(?:want|plan)\s+to\s+learn)\b",
    re.IGNORECASE,
)
EXPERIENCE_TERMS = re.compile(
    r"\b(?:опыт\w*|проект\w*|аналитик\w*|дашборд\w*|витрин\w*|"
    r"отч[её]т\w*|английск\w*|образовани\w*|статистик\w*|"
    r"experienc\w*|project\w*|dashboard\w*|english|degree|statistic\w*)\b",
    re.IGNORECASE,
)
PRACTICE_TERMS = re.compile(
    r"\b(?:разработал[аи]?|реализовал[аи]?|спроектировал[аи]?|сделал[аи]?|"
    r"собрал[аи]?|построил[аи]?|обучил[аи]?|обучал[аи]?|обработал[аи]?|"
    r"подготовил[аи]?|оценил[аи]?|внедрил[аи]?|оптимизировал[аи]?|"
    r"built|implemented|designed|developed|trained|evaluated|deployed|processed)\b",
    re.IGNORECASE,
)
GENERIC_OVERLAP = {
    "опыт",
    "знан",
    "умет",
    "навык",
    "работ",
    "хорош",
    "проект",
    "experience",
    "knowledg",
    "work",
    "skill",
    "project",
    "strong",
    "year",
}


class Requirement(BaseModel):
    priority: Priority
    excerpt: str
    skills: list[str]


class RequirementMatch(Requirement):
    evidence_ids: list[int]


def snippets(text: str) -> list[str]:
    fragments = re.split(r"\n+|(?<=[.!?])\s+(?=[A-ZА-ЯЁ])|[•●]", text)
    return list(
        dict.fromkeys(
            DUTY_PREFIX.sub("", " ".join(fragment.split()))
            for fragment in fragments
            if fragment.strip()
        )
    )


def internship_profile_skills(text: str) -> list[str]:
    found = {
        skill
        for fragment in snippets(text)
        for clause in PROFILE_CLAUSE.split(CONTACT.sub(" ", fragment))
        if not UNASSERTED_EXPERIENCE.search(clause)
        for skill in mentioned_skills(clause, internship=True)
    }
    return [skill for skill in INTERNSHIP_SKILL_LABELS if skill in found]


def profile_evidence(text: str, *, internship: bool = False) -> list[str]:
    found = []
    for fragment in snippets(text):
        if not 12 <= len(fragment) <= MAX_FACT_LENGTH or CONTACT.search(fragment):
            continue
        skills = (
            internship_profile_skills(fragment)
            if internship
            else mentioned_skills(fragment)
        )
        if skills or (
            EXPERIENCE_TERMS.search(fragment)
            and not (internship and UNASSERTED_EXPERIENCE.search(fragment))
        ):
            found.append((fragment, set(skills)))
        if not internship and len(found) == MAX_FACTS:
            break
    if not internship:
        return [fragment for fragment, _ in found]

    covered: set[str] = set()
    selected = []
    repeated = []
    for index, (fragment, skills) in sorted(
        enumerate(found), key=lambda item: not PRACTICE_TERMS.search(item[1][0])
    ):
        if skills - covered:
            selected.append(index)
            covered.update(skills)
            if len(selected) == MAX_FACTS:
                break
        else:
            repeated.append(index)
    selected.extend(repeated[: MAX_FACTS - len(selected)])
    return [found[index][0] for index in sorted(selected)]


def extract_requirements(vacancy: Vacancy) -> list[Requirement]:
    return extract_requirements_text(
        vacancy.requirements_text or "", vacancy.mentioned_skills
    )


def extract_requirements_text(
    text: str, skills: list[str], *, internship: bool = False
) -> list[Requirement]:
    items = []
    seen = set()
    priority: Priority | None = None
    in_other_section = False
    for line in snippets(text):
        section = SECTION.fullmatch(line)
        if section:
            header = section["header"]
            if OTHER_SECTIONS.search(header):
                priority = None
                in_other_section = True
            else:
                in_other_section = False
                priority = "preferred" if PREFERRED.search(header) else "required"
            line = section["first"] or ""
        if (
            in_other_section
            or not line
            or CONTACT.search(line)
            or line.casefold() in seen
        ):
            continue
        excerpt = line[:MAX_FACT_LENGTH]
        excerpt_skills = mentioned_skills(excerpt, internship=internship)
        if len(line) < 4 and not (internship and excerpt_skills):
            continue
        priority_for_line: Priority
        if PREFERRED.search(line):
            priority_for_line = "preferred"
        elif REQUIRED.search(line):
            priority_for_line = "required"
        elif priority:
            priority_for_line = priority
        else:
            continue
        seen.add(line.casefold())
        items.append(
            Requirement(
                priority=priority_for_line,
                excerpt=excerpt,
                skills=excerpt_skills,
            )
        )
    items.sort(key=lambda item: item.priority != "required")
    items = items[:MAX_REQUIREMENTS]
    found_skills = {skill for item in items for skill in item.skills}
    labels = INTERNSHIP_SKILL_LABELS if internship else SKILL_LABELS
    items.extend(
        Requirement(priority="unspecified", excerpt=labels[skill], skills=[skill])
        for skill in skills
        if skill in labels and skill not in found_skills
    )
    return items


def match_requirements(
    requirements: list[Requirement], facts: list[str]
) -> list[RequirementMatch]:
    fact_data = [
        (set(mentioned_skills(text)), set(search_terms(text))) for text in facts
    ]
    matches = []
    for requirement in requirements:
        skills = set(requirement.skills)
        words = search_terms(requirement.excerpt).keys() - GENERIC_OVERLAP
        evidence_ids = []
        for index, (fact_skills, fact_words) in enumerate(fact_data):
            if skills & fact_skills or (not skills and len(words & fact_words) >= 2):
                evidence_ids.append(index)
        matches.append(
            RequirementMatch(**requirement.model_dump(), evidence_ids=evidence_ids)
        )
    return matches
