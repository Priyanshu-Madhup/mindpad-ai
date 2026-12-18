"""Shared HTML helpers."""
from html.parser import HTMLParser
from typing import List


class _Stripper(HTMLParser):
    def __init__(self):
        super().__init__()
        self._parts: List[str] = []

    def handle_data(self, data: str):
        t = data.strip()
        if t:
            self._parts.append(t)

    def get_text(self) -> str:
        return " ".join(self._parts)


def strip_html(html: str) -> str:
    """Return the visible text of an HTML fragment, whitespace-joined."""
    s = _Stripper()
    s.feed(html)
    return s.get_text()
