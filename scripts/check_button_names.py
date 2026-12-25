"""Fail when a <button> in the pages or JS templates has no name a screen reader can announce."""

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BUTTON = re.compile(r"<button\b((?:\"[^\"]*\"|'[^']*'|[^>\"'])*)>(.*?)</button>", re.S)
HIDDEN = re.compile(r"<(\w+)[^>]*\baria-hidden=\"true\"[^>]*>.*?</\1>", re.S)


def nameless_buttons(text: str) -> list[int]:
    """Line numbers of buttons with neither an aria-label nor any letter or digit in their visible text."""
    lines = []
    for match in BUTTON.finditer(text):
        attributes, content = match.groups()
        visible = re.sub(r"<[^>]*>", "", HIDDEN.sub("", content))
        if not re.search(r"\baria-label(ledby)?=[\"'][^\"']", attributes) and not re.search(r"\w", visible):
            lines.append(text.count("\n", 0, match.start()) + 1)
    return lines


def main() -> int:
    assert nameless_buttons('<button id="x" title="Close">×</button>') == [1]
    assert nameless_buttons('<button><span aria-hidden="true">a</span></button>') == [1]
    assert nameless_buttons('<button aria-label="Close">×</button>\n<button>Save</button>') == []
    failures = [f"{path.name}:{line}" for path in sorted([*ROOT.glob("*.html"), *ROOT.glob("*.js")]) for line in nameless_buttons(path.read_text("utf-8"))]
    for failure in failures:
        print(f"{failure}: button has no accessible name; add an aria-label")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
