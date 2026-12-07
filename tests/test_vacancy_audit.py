from datetime import date

from app import trudvsem


def test_roles_from_reporting_and_data_duties():
    analyst = {
        "requirements": "Продвинутый Excel. Практический опыт SQL будет преимуществом.",
        "duty": "Анализ исходных данных для расчета показателей и подготовка отчетов.",
    }
    assert trudvsem.domestic_role(analyst, "Аналитик") == "data_analyst"
    restricted = analyst | {"duty": "Для участников СВО. " + analyst["duty"]}
    assert trudvsem.domestic_role(restricted, "Аналитик") is None
    assert (
        trudvsem.domestic_role(analyst | {"duty": "Согласование счетов."}, "Аналитик")
        is None
    )
    title = "Специалист по поддержке маркетинговой отчетности, г.Санкт-Петербург"
    reporting = {
        "duty": "Готовить аналитические обзоры и дорабатывать модели Power BI."
    }
    assert trudvsem.domestic_role(reporting, title) == "bi_analyst"
    assert (
        trudvsem.domestic_role({"duty": "Сброс паролей пользователей Power BI."}, title)
        is None
    )


def test_old_listing_requires_recent_update_and_open_detail(monkeypatch):
    old = {
        "job-name": "Аналитик данных",
        "creation-date": "2026-05-27",
        "date_modify": "2026-11-10T15:52:03+0300",
    }
    rows = [
        dict(old, id="active"),
        dict(old, id="closed"),
        dict(old, id="stale", date_modify="2026-10-01T12:00:00+0300"),
        dict(old, id="outside", **{"creation-date": "2026-01-01"}),
    ]
    for row in rows:
        row["vac_url"] = f"https://trudvsem.ru/vacancy/card/company/{row['id']}"
    monkeypatch.setattr(trudvsem, "QUERIES", ("аналитик данных",))
    monkeypatch.setattr(trudvsem, "fetch_query", lambda *_: ({}, rows))
    checked = []

    def detail(url, external_id):
        checked.append(external_id)
        return external_id == "active"

    monkeypatch.setattr(trudvsem, "is_available", detail)
    assert trudvsem.audit(date(2026, 11, 30), 180)[1] == []
    report, vacancies = trudvsem.audit(
        date(2026, 11, 30), 180, check_recent_updates=True
    )
    assert checked == ["active", "closed"]
    assert [row["external_id"] for row in vacancies] == ["active"]
    assert report["excluded"]["closed_on_detail_check"] == 1
    assert report["eligible_in_last_30_days"] == 0


def test_audit_reads_next_page_and_keeps_only_vacancy_metadata(monkeypatch):
    monkeypatch.setattr(trudvsem, "QUERIES", ("аналитик данных",))
    monkeypatch.setattr(trudvsem, "PAGE_SIZE", 2)
    base_record = {
        "creation-date": "2026-11-09",
        "region": {"name": "Город Москва"},
        "requirements": "<p>SQL и Python</p>",
        "currency": "«руб.»",
        "contact_person": "contact field",
        "contact_list": ["contact field"],
    }
    pages = [
        [
            dict(base_record, id="senior", **{"job-name": "Главный аналитик данных"}),
            dict(base_record, id="irrelevant", **{"job-name": "Бухгалтер"}),
        ],
        [
            dict(
                base_record,
                id="junior",
                **{"job-name": "Junior аналитик по данным"},
                vac_url="https://trudvsem.ru/vacancy/card/partner/junior?tracking=yes",
                employment="Дистанционная (удаленная) работа",
            )
        ],
    ]

    def fetch_page(query, modified_from, page_number):
        assert query == "аналитик данных"
        assert modified_from == "2026-10-30T21:00:00Z"
        return 3, pages[page_number]

    monkeypatch.setattr(trudvsem, "fetch_page", fetch_page)

    report, vacancies = trudvsem.audit(date(2026, 11, 29))

    assert report["eligible_in_last_30_days"] == 1
    assert report["queries"]["аналитик данных"]["pages_read"] == 2
    assert report["excluded"] == {"other_titles": 1, "explicit_senior_titles": 1}
    assert vacancies == [
        {
            "external_id": "junior",
            "title": "Junior аналитик по данным",
            "role": "data_analyst",
            "region": "Город Москва",
            "published_on": "2026-11-09",
            "url": "https://trudvsem.ru/vacancy/card/partner/junior",
            "grade": "junior",
            "work_mode": "remote",
            "salary_min": None,
            "salary_max": None,
            "currency": "RUB",
            "has_requirements_text": True,
            "mentioned_skills": ["sql", "python"],
            "employer": None,
            "requirements_text": "Требования\nSQL и Python",
        }
    ]
