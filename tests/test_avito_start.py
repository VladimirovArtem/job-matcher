from email.message import Message
from io import BytesIO
from urllib.request import Request

import pytest

from app import avito_start


def catalog(go="Пока закрыто", ds="Пока закрыто"):
    return f"""
    <div class="card">
      <a href="https://start.avito.ru/tech">
        <div class="tn-atom">{go}</div>
        <div class="card-title"><h3 class="tn-atom">Стажировка для разработчиков</h3></div>
      </a>
    </div>
    <div class="card">
      <a href="/datascience-internship">
        <div class="tn-atom">{ds}</div>
        <div class="card-title"><h3 class="tn-atom">Стажировка Data Science</h3></div>
      </a>
    </div>
    <div class="card">
      <a href="/datascience-bootcamp">
        <div class="tn-atom">Идёт набор</div>
      </a>
    </div>
    """


def detail(path, content):
    return f"""
    <html>
      <head><link rel="canonical" href="https://start.avito.ru{path}"></head>
      <body>{content}</body>
    </html>
    """


@pytest.fixture
def pages(monkeypatch):
    tests = {
        "/robots.txt": "User-agent: *\nDisallow: /tech/form\n",
        "/internships": catalog(),
        "/tech": detail(
            "/tech",
            '<div class="t-rec" id="status">'
            '<div class="tn-atom">Закрыта</div>'
            '<div class="tn-atom">Регистрация</div>'
            "</div>",
        ),
        "/datascience-internship": detail(
            "/datascience-internship",
            '<h2 class="tn-atom">Регистрация закрыта</h2>',
        ),
    }
    calls = []

    def fetch(path):
        calls.append(path)
        return tests[path]

    monkeypatch.setattr(avito_start, "_fetch", fetch)
    return tests, calls


def test_reads_each_known_public_page_once(pages):
    _, calls = pages
    assert avito_start.check_program_statuses() == {
        "tech-backend": "closed",
        "datascience-internship": "closed",
    }
    assert calls == ["/robots.txt", "/internships", "/tech", "/datascience-internship"]


def test_open_requires_application_evidence_and_no_detail_contradiction(pages):
    tests, calls = pages
    tests["/internships"] = catalog(go="Идёт набор", ds="Идёт набор")
    tests["/tech"] = detail(
        "/tech",
        '<div class="tn-atom">Бэкенд-команды работают на Go.</div>'
        '<a class="tn-atom" href="/tech/form">Подать заявку</a>',
    )
    assert avito_start.check_program_statuses() == {
        "tech-backend": "open",
        "datascience-internship": "unverified",
    }
    assert "/tech/form" not in calls


def test_go_mention_outside_backend_does_not_confirm_open(pages):
    tests, _ = pages
    tests["/internships"] = catalog(go="Идет набор")
    tests["/tech"] = detail(
        "/tech",
        '<div class="tn-atom">Бэкенд-команды работают на Python.</div>'
        '<div class="tn-atom">Команды QA работают на Go.</div>'
        '<a class="tn-atom" href="/tech/form">Подать заявку</a>',
    )
    assert avito_start.check_program_statuses()["tech-backend"] == "unverified"


def test_rejects_non_apply_and_disabled_links(pages):
    tests, _ = pages
    tests["/internships"] = catalog(ds="Идёт набор")
    tests["/datascience-internship"] = detail(
        "/datascience-internship",
        '<a href="/questionnaire">Подать заявку</a>'
        '<a href="/datascience-internship-form" aria-disabled="true">Подать заявку</a>'
        '<a href="/datascience-internship-form" style="display: none">Подать заявку</a>'
        '<a href="#form">Подать заявку</a>',
    )
    assert (
        avito_start.check_program_statuses()["datascience-internship"] == "unverified"
    )


def test_recognizes_confirmed_embedded_application(pages):
    tests, _ = pages
    tests["/internships"] = catalog(ds="Идёт набор")
    tests["/datascience-internship"] = detail(
        "/datascience-internship",
        '<a href="#form">Откликнуться</a><section id="form"><form></form></section>',
    )
    assert avito_start.check_program_statuses()["datascience-internship"] == "open"


def test_robots_denial_prevents_fetching_html(pages):
    tests, calls = pages
    tests["/robots.txt"] = "User-agent: *\nDisallow: /data*ship$\n"
    with pytest.raises(ValueError, match="robots.txt disallows"):
        avito_start.check_program_statuses()
    assert calls == ["/robots.txt"]


def test_requires_expected_catalog_markup(pages):
    tests, _ = pages
    tests["/internships"] = "<p>Сервис временно недоступен</p>"
    with pytest.raises(ValueError, match="missing Avito Start program card"):
        avito_start.check_program_statuses()


def test_rejects_redirects_before_requesting_destination():
    handler = avito_start._RejectRedirect()
    with pytest.raises(ValueError, match="redirected"):
        handler.redirect_request(
            Request("https://start.avito.ru/tech"),
            None,
            302,
            "Redirect",
            {},
            "https://start.avito.ru/tech/form",
        )


def test_fetch_accepts_landing_page_size_and_bounds_the_read(monkeypatch):
    class Response(BytesIO):
        status = 200
        headers = Message()

        def geturl(self):
            return "https://start.avito.ru/tech"

        def open(self, request, *, timeout):
            return self

    Response.headers["Content-Type"] = "text/html"
    # The observed program pages were about two megabytes of HTML.
    html = b"<!--" + b"x" * (2 * 1024 * 1024) + b"-->"
    monkeypatch.setattr(avito_start, "build_opener", lambda *_: Response(html))
    assert avito_start._fetch("/tech") == html.decode()

    html = b"x" * (avito_start.MAX_HTML_BYTES + 1)
    with pytest.raises(ValueError, match="oversized"):
        avito_start._fetch("/tech")
