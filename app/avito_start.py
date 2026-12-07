"""Check the two public program statuses at Avito Start."""

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from itertools import pairwise
from typing import Literal
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

ORIGIN = "https://start.avito.ru"
CATALOG = "/internships"
PROGRAMS = {
    "tech-backend": "/tech",
    "datascience-internship": "/datascience-internship",
}
FORM_PATHS = {
    "/tech": frozenset({"/tech/form", "/tech/form-2"}),
    "/datascience-internship": frozenset({"/datascience-internship-form"}),
}
USER_AGENT = "JobMatcherCatalog/0.1"
ROBOT_AGENT = USER_AGENT.split("/", 1)[0].casefold()
PUBLIC_PATHS = {CATALOG, *PROGRAMS.values()}
MAX_HTML_BYTES = 4 * 1024 * 1024
MAX_ROBOTS_BYTES = 64 * 1024
TIMEOUT = 10

ProgramStatus = Literal["open", "closed", "unverified"]
BADGES: dict[str, ProgramStatus] = {"идет набор": "open", "пока закрыто": "closed"}
APPLICATION_LABELS = frozenset(
    {"подать заявку", "подать заявку на стажировку", "откликнуться", "заполнить анкету"}
)
CLOSED_LABELS = frozenset(
    {"регистрация закрыта", "набор закрыт", "прием заявок закрыт"}
)
VOID = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)


class _RejectRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("Avito Start redirected a public source URL")


def _fetch(path: str) -> str:
    if path == "/robots.txt":
        mime, max_bytes = "text/plain", MAX_ROBOTS_BYTES
    elif path in PUBLIC_PATHS:
        mime, max_bytes = "text/html", MAX_HTML_BYTES
    else:
        raise ValueError("unrecognized Avito Start public path")
    url = f"{ORIGIN}{path}"
    request = Request(url, headers={"Accept": mime, "User-Agent": USER_AGENT})
    with build_opener(_RejectRedirect()).open(request, timeout=TIMEOUT) as response:
        if (
            response.status != 200
            or response.geturl() != url
            or response.headers.get_content_type() != mime
        ):
            raise ValueError("unexpected Avito Start response")
        raw = response.read(max_bytes + 1)
    if not raw or len(raw) > max_bytes:
        raise ValueError("empty or oversized Avito Start response")
    return raw.decode("utf-8-sig")


def _robot_rules(text: str) -> list[tuple[str, str]]:
    groups = []
    agents = []
    rules = []
    for line in text.splitlines():
        field_name, colon, value = line.split("#", 1)[0].partition(":")
        field_name, value = field_name.strip().casefold(), value.strip()
        if colon and field_name == "user-agent" and value:
            if rules:
                groups.append((agents, rules))
                agents, rules = [], []
            agents.append(value.casefold())
        elif colon and field_name in {"allow", "disallow"} and agents:
            rules.append((field_name, value))
    if agents:
        groups.append((agents, rules))
    if not groups:
        raise ValueError("unexpected Avito Start robots.txt")
    exact = [rules for agents, rules in groups if ROBOT_AGENT in agents]
    selected = exact or [rules for agents, rules in groups if "*" in agents]
    return [rule for rules in selected for rule in rules]


def _allows(path: str, rules: list[tuple[str, str]]) -> bool:
    matches = []
    for name, pattern in rules:
        if not pattern:
            continue
        literal = pattern.removesuffix("$")
        expression = ".*".join(re.escape(part) for part in literal.split("*"))
        if re.match(expression + ("$" if pattern.endswith("$") else ""), path):
            matches.append((len(literal.encode("utf-8")), name == "allow"))
    return max(matches, default=(0, True))[1]


def _plain(text: str) -> str:
    return " ".join(text.split()).casefold().replace("ё", "е")


@dataclass
class _Element:
    name: str
    href: str
    record: str | None
    in_card: bool
    ignored: bool
    is_block: bool
    chunks: list[str] | None
    labels: list[str] = field(default_factory=list)


@dataclass
class _Link:
    href: str
    text: str
    in_card: bool
    labels: list[str]


class _ProgramPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.stack: list[_Element] = []
        self.links: list[_Link] = []
        self.blocks: list[tuple[str | None, str]] = []
        self.canonicals: set[str] = set()
        self.fragment_targets: set[str] = set()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = {key: value or "" for key, value in attrs}
        classes = set(attributes.get("class", "").split())
        parent = self.stack[-1] if self.stack else None
        ignored = (
            (parent is not None and parent.ignored)
            or tag in {"head", "script", "style", "template"}
            or "hidden" in attributes
            or attributes.get("aria-hidden") == "true"
            or re.search(
                r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b",
                attributes.get("style", ""),
                re.IGNORECASE,
            )
            is not None
        )
        if tag == "link" and attributes.get("rel", "").casefold() == "canonical":
            self.canonicals.add(attributes.get("href", ""))
        if not ignored:
            self.fragment_targets.update(
                attributes[key] for key in ("id", "name") if attributes.get(key)
            )
        if tag in VOID:
            return

        is_block = "tn-atom" in classes or tag in {"h1", "h2", "h3"}
        href = attributes.get("href", "")
        if "disabled" in attributes or attributes.get("aria-disabled") == "true":
            href = ""
        self.stack.append(
            _Element(
                name=tag,
                href=href,
                record=(
                    attributes.get("id")
                    if "t-rec" in classes
                    else parent.record
                    if parent
                    else None
                ),
                in_card="card" in classes or (parent is not None and parent.in_card),
                ignored=ignored,
                is_block=is_block,
                chunks=[] if not ignored and (is_block or tag == "a") else None,
            )
        )

    def handle_data(self, data: str) -> None:
        if self.stack and not self.stack[-1].ignored:
            for frame in self.stack:
                if frame.chunks is not None:
                    frame.chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].name == tag:
                while len(self.stack) > index:
                    self._finish_element()
                break

    def _finish_element(self) -> None:
        frame = self.stack.pop()
        if frame.chunks is None:
            return
        text = _plain("".join(frame.chunks))
        if not text:
            return
        if frame.is_block:
            self.blocks.append((frame.record, text))
            for parent in reversed(self.stack):
                if parent.name == "a":
                    parent.labels.append(text)
                    break
        if frame.name == "a" and frame.href:
            self.links.append(_Link(frame.href, text, frame.in_card, frame.labels))


def _parse(html: str) -> _ProgramPage:
    page = _ProgramPage()
    page.feed(html)
    page.close()
    return page


def _public_path(href: str, page_path: str) -> str | None:
    parts = urlsplit(urljoin(f"{ORIGIN}{page_path}", href))
    if parts.scheme == "https" and parts.netloc.casefold() == "start.avito.ru":
        return parts.path.rstrip("/")
    return None


def _card_statuses(page: _ProgramPage) -> dict[str, ProgramStatus]:
    statuses = {}
    for key, path in PROGRAMS.items():
        cards = [
            link
            for link in page.links
            if link.in_card and _public_path(link.href, CATALOG) == path
        ]
        if not cards:
            raise ValueError("missing Avito Start program card")
        found = {
            BADGES[label]
            for card in cards
            for label in [card.text, *card.labels]
            if label in BADGES
        }
        statuses[key] = found.pop() if len(found) == 1 else "unverified"
    return statuses


def _offers_application(page: _ProgramPage, path: str) -> bool:
    for link in page.links:
        if link.text not in APPLICATION_LABELS:
            continue
        target = _public_path(link.href, path)
        if target in FORM_PATHS[path]:
            return True
        fragment = urlsplit(link.href).fragment
        if (
            target == path
            and fragment in {"form", "registration"}
            and fragment in page.fragment_targets
        ):
            return True
    return False


def _registration_closed(page: _ProgramPage) -> bool:
    blocks = page.blocks
    if any(text in CLOSED_LABELS for _, text in blocks):
        return True
    return any(
        record is not None
        and record == next_record
        and {text, next_text} == {"регистрация", "закрыта"}
        for (record, text), (next_record, next_text) in pairwise(blocks)
    )


def _detail_status(page: _ProgramPage, path: str) -> ProgramStatus:
    if page.canonicals != {f"{ORIGIN}{path}"}:
        raise ValueError("unexpected Avito Start program page")
    closed = _registration_closed(page)
    application = _offers_application(page, path)
    if closed:
        return "unverified" if application else "closed"
    if not application:
        return "unverified"
    if path == PROGRAMS["tech-backend"] and not any(
        re.search(r"\bgo\b", text) and re.search(r"б[эе]кенд|\bbackend\b", text)
        for _, text in page.blocks
    ):
        return "unverified"
    return "open"


def check_program_statuses() -> dict[str, ProgramStatus]:
    """Read only the official catalog and two known program landing pages."""
    rules = _robot_rules(_fetch("/robots.txt"))
    if not all(_allows(path, rules) for path in PUBLIC_PATHS):
        raise ValueError("Avito Start robots.txt disallows a required public path")
    listed = _card_statuses(_parse(_fetch(CATALOG)))
    result: dict[str, ProgramStatus] = {}
    for key, path in PROGRAMS.items():
        detail = _detail_status(_parse(_fetch(path)), path)
        result[key] = detail if detail == listed[key] else "unverified"
    return result
