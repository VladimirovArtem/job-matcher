import re
from html.parser import HTMLParser

MAX_REQUIREMENTS_CHARS = 20_000


class DescriptionParser(HTMLParser):
    breaks = frozenset(
        ("br", "div", "h1", "h2", "h3", "h4", "li", "ol", "p", "tr", "ul")
    )
    ignored = frozenset(("script", "style"))

    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self.depth = 0

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag in self.ignored:
            self.depth += 1
        elif tag in self.breaks and not self.depth:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.ignored and self.depth:
            self.depth -= 1
        elif tag in self.breaks and not self.depth:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.depth:
            self.parts.append(data)


def description_lines(value: str) -> str:
    parser = DescriptionParser()
    parser.feed(value)
    parser.close()
    lines = [" ".join(line.split()) for line in "".join(parser.parts).splitlines()]
    text = "\n".join(line for line in lines if line)
    return re.sub(r"\x00", "", text)[:MAX_REQUIREMENTS_CHARS]
