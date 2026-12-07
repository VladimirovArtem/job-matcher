import re
from datetime import datetime
from fractions import Fraction
from typing import Annotated

from pydantic import (
    BaseModel,
    BeforeValidator,
    Field,
    StringConstraints,
    field_validator,
)

from app.catalog import WorkMode
from app.internship_catalog import Internship, Track
from app.requirements import (
    MAX_FACT_LENGTH,
    MAX_FACTS,
    Requirement,
    extract_requirements_text,
    internship_profile_skills,
)
from app.skills import INTERNSHIP_SKILL_LABELS, mentioned_skills

Skill = Annotated[str, StringConstraints(max_length=32)]
Fact = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=MAX_FACT_LENGTH)
]
ALTERNATIVE = re.compile(r"\b(?:или|либо|or)\b", re.IGNORECASE)
SKILL_EXAMPLES = {"relational_databases": {"postgresql"}}


def blank_to_none(value):
    return None if value == "" else value


class InternshipCriteria(BaseModel):
    track: Track = "go_backend"
    skills: list[Skill] = Field(
        default_factory=list, max_length=len(INTERNSHIP_SKILL_LABELS)
    )
    facts: list[Fact] = Field(default_factory=list, max_length=MAX_FACTS)
    city: Annotated[str | None, BeforeValidator(blank_to_none)] = Field(
        default=None, max_length=100
    )
    work_mode: Annotated[WorkMode | None, BeforeValidator(blank_to_none)] = None
    max_weekly_hours: Annotated[int | None, BeforeValidator(blank_to_none)] = Field(
        default=None, ge=1, le=60
    )

    @field_validator("skills")
    @classmethod
    def known_skills(cls, values: list[str]) -> list[str]:
        if set(values) - INTERNSHIP_SKILL_LABELS.keys():
            raise ValueError("unknown internship skill")
        return list(dict.fromkeys(values))

    @field_validator("facts")
    @classmethod
    def distinct_facts(cls, values: list[str]) -> list[str]:
        return list(dict.fromkeys(fact for fact in values if fact))


class MatchedRequirement(Requirement):
    matched_skills: list[str]
    covered: bool
    evidence: list[str]


class InternshipFit(BaseModel):
    internship: Internship
    requirements: list[MatchedRequirement]
    required_total: int
    required_covered: int
    unconfirmed_conditions: list[str]


def explain_requirements(
    internship: Internship, criteria: InternshipCriteria
) -> list[MatchedRequirement]:
    selected = set(criteria.skills)
    facts = [
        (fact, selected.intersection(internship_profile_skills(fact)))
        for fact in criteria.facts
    ]
    matches = []
    for requirement in extract_requirements_text(
        internship.requirements_text or "", internship.mentioned_skills, internship=True
    ):
        matches_by_skill = [
            selected.intersection({skill}.union(SKILL_EXAMPLES.get(skill, ())))
            for skill in requirement.skills
        ]
        matched = set().union(*matches_by_skill)
        alternatives = ALTERNATIVE.split(requirement.excerpt)
        single_skill_alternatives = len(alternatives) > 1 and all(
            len(mentioned_skills(part, internship=True)) <= 1 for part in alternatives
        )
        covered = bool(matched) and (all(matches_by_skill) or single_skill_alternatives)
        matches.append(
            MatchedRequirement(
                **requirement.model_dump(),
                matched_skills=[
                    label
                    for key, label in INTERNSHIP_SKILL_LABELS.items()
                    if key in matched
                ],
                covered=covered,
                evidence=[fact for fact, fact_skills in facts if fact_skills & matched][
                    :3
                ],
            )
        )
    return matches


def rank_internships(
    internships: list[Internship], criteria: InternshipCriteria, *, now: datetime
) -> list[InternshipFit]:
    matches = []
    for internship in internships:
        if (
            internship.track != criteria.track
            or internship.status == "closed"
            or (internship.deadline is not None and internship.deadline <= now)
        ):
            continue
        unconfirmed = []
        if criteria.city:
            if internship.cities and criteria.city.casefold() not in {
                city.casefold() for city in internship.cities
            }:
                continue
            if not internship.cities:
                unconfirmed.append("город")
        if criteria.work_mode:
            if internship.work_mode and internship.work_mode != criteria.work_mode:
                continue
            if not internship.work_mode:
                unconfirmed.append("формат")
        if criteria.max_weekly_hours is not None:
            if internship.weekly_hours is None:
                unconfirmed.append("нагрузка")
            elif internship.weekly_hours > criteria.max_weekly_hours:
                continue
        requirements = explain_requirements(internship, criteria)
        required = [item for item in requirements if item.priority == "required"]
        matches.append(
            InternshipFit(
                internship=internship,
                requirements=requirements,
                required_total=len(required),
                required_covered=sum(item.covered for item in required),
                unconfirmed_conditions=unconfirmed,
            )
        )

    def order(fit: InternshipFit) -> tuple:
        return (
            fit.internship.status != "open",
            -Fraction(fit.required_covered, fit.required_total or 1),
            -fit.required_covered,
            -sum(
                item.covered
                for item in fit.requirements
                if item.priority == "preferred"
            ),
            -sum(
                item.covered
                for item in fit.requirements
                if item.priority == "unspecified"
            ),
            len(fit.unconfirmed_conditions),
            fit.internship.deadline is None,
            fit.internship.deadline or now,
            fit.internship.title.casefold(),
            fit.internship.source,
            fit.internship.external_id,
        )

    return sorted(matches, key=order)
