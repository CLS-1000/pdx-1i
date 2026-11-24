"""The published site ships only named ui/ files, never the archive."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "pages.yml"
ARCHIVED = "remixed-6acff62b.html"


def _published_sources() -> list[str]:
    text = WORKFLOW.read_text(encoding="utf-8")
    return re.findall(r"^\s*cp\s+(\S+)\s+_site/", text, flags=re.MULTILINE)


def test_pages_publishes_only_ui_files() -> None:
    sources = _published_sources()
    assert sources, "pages.yml stages no files; the parser no longer matches it"
    for src in sources:
        assert src.startswith("ui/"), f"pages.yml publishes {src} from outside ui/"


def test_pages_never_publishes_the_archive() -> None:
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "archive/" not in text
    assert ARCHIVED not in text


def test_hand_coded_political_web_is_archived_not_served() -> None:
    assert (ROOT / "archive" / "political-web" / ARCHIVED).is_file()
    assert not (ROOT / ARCHIVED).exists()
    assert not (ROOT / "ui" / ARCHIVED).exists()
