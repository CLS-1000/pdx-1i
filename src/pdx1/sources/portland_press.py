"""
Portland metro press -- local news RSS.

Five tracked feeds: OregonLive, Willamette Week, KOIN, Pamplin Media, NW Politics.

Press items are secondary sources. They rate lower on credibility than a filed record
and map to the REPORTED confidence tier, because what they establish is that something
was reported -- not that it happened.

Unlike the filed-record adapters, nothing here needs a field mapping: RSS is a standard
format and `feedparser` reads a real feed the same way it reads the fixture. What live
mode does need is *all five* feeds. `_fetch_live` polls each and wraps the bodies in
one envelope, so a single cached payload covers the whole set and one dead outlet costs
that outlet only.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

import feedparser

from ..models import DATE_MISSING_KEY, Signal, SourceType
from .base import LiveSourceAdapter

logger = logging.getLogger(__name__)

#: Tracked feeds. Live mode polls every one of them.
#
#: Verified 2026-09-22 with a browser-style User-Agent -- all five return RSS:
#:   OregonLive       Arc outbound feed
#:   Willamette Week  moved to the Arc outbound feed (old /feed/ is 404)
#:   KOIN             WordPress feed
#:   Pamplin Media    pamplinmedia.com is gone since the 2024 Carpenter Media sale;
#:                    the Portland Tribune feed replaces it
#:   NW Politics      OPB's all-local-news feed. OPB publishes no politics-only feed,
#:                    so this outlet is broader than its label.
FEEDS: dict[str, str] = {
    "OregonLive": "https://www.oregonlive.com/arc/outboundfeeds/rss/",
    "Willamette Week": "https://www.wweek.com/arc/outboundfeeds/rss/?outputType=xml",
    "KOIN": "https://www.koin.com/feed/",
    "Pamplin Media": "https://portlandtribune.com/feed/",
    "NW Politics": "https://www.opb.org/arc/outboundfeeds/rss/?outputType=xml",
}

#: Declared so the adapter still satisfies the single-`feed_url` contract every other
#: adapter follows. `_fetch_live` polls the whole FEEDS map rather than just this one.
_PRIMARY_FEED_URL = FEEDS["OregonLive"]

#: Marks the multi-feed envelope `_fetch_live` produces, so `parse` can tell it from a
#: bare RSS document without guessing.
_ENVELOPE_KEY = "pdx1_press_feeds"


def _entry_datetime(entry: object) -> datetime | None:
    """
    The feed entry's timestamp, timezone-aware, or None when it carries no usable date.

    feedparser normalises the parsed-time struct to UTC, so a naive struct is UTC by
    construction. An undated entry is not dropped: the caller stamps fetch time as a
    placeholder and sets `meta["date_missing"]`, so it fails the velocity gate rather
    than passing as brand new.
    """
    parsed = getattr(entry, "published_parsed", None) or getattr(
        entry, "updated_parsed", None
    )
    if parsed is None:
        return None
    return datetime(*parsed[:6], tzinfo=timezone.utc)


def _dated(entry: object) -> tuple[datetime, dict | None]:
    """(published_at, meta): the entry date, or fetch time plus the date_missing flag."""
    when = _entry_datetime(entry)
    if when is None:
        return datetime.now(timezone.utc), {DATE_MISSING_KEY: True}
    return when, None


class PortlandPressAdapter(LiveSourceAdapter):
    """Parses Portland-area news RSS into signals."""

    name = "PORTLAND_PRESS"
    source_type = SourceType.PORTLAND_PRESS
    credibility = 0.6
    feed_url = _PRIMARY_FEED_URL

    def __init__(self, *args, feeds: dict[str, str] | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.feeds = dict(feeds) if feeds is not None else dict(FEEDS)

    # ── Live fetch ───────────────────────────────────────────────────────────

    def _fetch_live(self) -> str:
        """
        Poll every tracked feed and wrap the bodies in one envelope.

        One outlet being down must not cost the other four, so a failed feed is logged
        and skipped. If every feed fails the error is raised, which lets the base class
        fall back to the last-good cache exactly as a single failed GET would.
        """
        bodies: list[dict[str, str]] = []
        failures: list[str] = []
        # `_get` records the status of whichever request ran last, which for a
        # multi-feed adapter is whichever outlet happens to sort last -- so a run that
        # collected four outlets fine would report the fifth one's 404 and read as
        # broken. Track the last status that actually contributed a body instead.
        contributing_status: int | None = None

        for outlet, url in self.feeds.items():
            try:
                response = self._get(url)
                response.raise_for_status()
            except Exception as exc:  # noqa: BLE001 - one dead outlet is not fatal
                logger.warning("%s: feed %s failed: %s", self.name, outlet, exc)
                failures.append(f"{outlet}: {type(exc).__name__}")
                continue
            bodies.append({"outlet": outlet, "body": response.text})
            contributing_status = getattr(response, "status_code", None)

        if not bodies:
            raise RuntimeError(
                f"{self.name}: every tracked feed failed ({'; '.join(failures)})"
            )
        self._http_status = contributing_status
        if failures:
            logger.info(
                "%s: %d of %d feeds returned (%s unavailable)",
                self.name,
                len(bodies),
                len(self.feeds),
                len(failures),
            )
        return json.dumps({_ENVELOPE_KEY: bodies})

    # ── Parsing ──────────────────────────────────────────────────────────────

    def parse(self, raw: str) -> list[Signal]:
        """Parse either a single RSS document or the multi-feed envelope."""
        text = raw.lstrip()
        if text.startswith("{"):
            envelope = json.loads(text)
            entries = envelope.get(_ENVELOPE_KEY)
            if isinstance(entries, list):
                signals: list[Signal] = []
                for item in entries:
                    signals.extend(self._parse_feed(item.get("body", "")))
                return signals
        return self._parse_feed(raw)

    def _parse_feed(self, raw: str) -> list[Signal]:
        feed = feedparser.parse(raw)
        outlet = getattr(feed.feed, "title", None) or self.name
        signals: list[Signal] = []

        for entry in feed.entries:
            title = getattr(entry, "title", "").strip()
            summary = getattr(entry, "summary", "").strip()
            # Join only the parts that exist -- composing "{title}. {summary}"
            # unconditionally turns an entry with neither into a bare ".".
            body = ". ".join(part for part in (title, summary) if part)
            if not body:
                continue

            published_at, meta = _dated(entry)
            signals.append(
                Signal(
                    source=self.name,
                    source_type=self.source_type,
                    text=body,
                    title=title or None,
                    url=getattr(entry, "link", None),
                    author=getattr(entry, "author", None) or outlet,
                    published_at=published_at,
                    credibility=self.credibility,
                    meta=meta,
                )
            )

        return signals
