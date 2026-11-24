"""
Watch adapter -- infrastructure monitor.

Polls a public endpoint (RSS or plain text) for a monitored body and emits Signal
objects with source_type=WATCH. Credibility is REPORTED because the signals come from
the body's own communications channel rather than a regulatory filing.

In fixture mode the adapter reads from a local file, as all adapters do. In live mode
it fetches the endpoint registered on the WatchTarget via httpx.
"""

from __future__ import annotations

from datetime import datetime, timezone

import feedparser

from ..models import DATE_MISSING_KEY, Signal, SourceType
from ..sources.base import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_RETRY_BACKOFF_S,
    DEFAULT_RETRY_BUDGET_S,
    LiveSourceAdapter,
)
from . import WatchTarget


class WatchAdapter(LiveSourceAdapter):
    """
    Infrastructure monitor adapter.

    Takes a WatchTarget (name + endpoint), polls its RSS feed, and returns Signals.
    One WatchAdapter instance covers one monitored body.
    """

    source_type = SourceType.WATCH
    # Infrastructure body communications are secondary; same band as press.
    credibility = 0.6

    def __init__(
        self,
        target: WatchTarget,
        fixture_path=None,
        timeout: int = 60,
        live: bool = False,
        cache_dir=None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        retry_backoff_s: float = DEFAULT_RETRY_BACKOFF_S,
        retry_budget_s: float = DEFAULT_RETRY_BUDGET_S,
    ) -> None:
        super().__init__(
            fixture_path=fixture_path,
            timeout=timeout,
            live=live,
            cache_dir=cache_dir,
            max_attempts=max_attempts,
            retry_backoff_s=retry_backoff_s,
            retry_budget_s=retry_budget_s,
        )
        self._target = target
        self.name = f"WATCH/{target.name}"
        self.feed_url = target.endpoint

    def parse(self, raw: str) -> list[Signal]:
        """Parse an RSS/Atom payload from the monitored endpoint."""
        feed = feedparser.parse(raw)
        outlet = getattr(feed.feed, "title", None) or self._target.name
        signals: list[Signal] = []

        for entry in feed.entries:
            title = getattr(entry, "title", "").strip()
            summary = getattr(entry, "summary", "").strip()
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
                    author=outlet,
                    published_at=published_at,
                    credibility=self.credibility,
                    meta=meta,
                )
            )

        return signals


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
