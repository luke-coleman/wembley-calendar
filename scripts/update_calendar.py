#!/usr/bin/env python3
"""Scrape Wembley Stadium upcoming events and build a subscribable .ics calendar.

Zero third-party dependencies (Python 3.10+ standard library only).
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

WEMBLEY_BASE_URL = "https://www.wembleystadium.com"
WEMBLEY_EVENTS_URL = f"{WEMBLEY_BASE_URL}/events"
LONDON_TZ = ZoneInfo("Europe/London")
USER_AGENT = "wembley-calendar-bot/1.0 (+https://github.com/luke-coleman/wembley-calendar)"
CALENDAR_NAME = "Wembley Stadium Events"
CALENDAR_DESC = "All-day calendar of upcoming and recent events at Wembley Stadium, London."
VENUE_LOCATION = "Wembley Stadium, London HA9 0WS, UK"

# Default fallback mapping if the <select id="events"> dropdown is ever absent.
DEFAULT_CATEGORY_MAP = {
    "B89CDC5F-38F6-4644-AD80-7C58F916555F": "Football",
    "83AC3CBC-B9D4-4EFA-BCED-1AEFB3317C47": "Concerts",
    "6ADAC2E5-4ED6-4BB9-A518-585459126C4E": "Other Sports",
    "8B68CB7E-383A-4A39-AC85-B8E7B72C80DA": "NFL",
    "6CB79DE8-4028-4BE0-8515-9A81474FE261": "Other Events",
}

# Suffixes that indicate secondary sub-listings for an already-listed main event.
SUB_LISTING_SUFFIX_RE = re.compile(
    r"\s*(?:[-–—|:]\s*|\(\s*)(?:away\s+supporters?|away\s+fans?|home\s+supporters?|"
    r"club\s+wembley|hospitality(?:\s+only)?)\s*\)?\s*$",
    re.IGNORECASE,
)

DATE_FORMATS = (
    "%d %b %Y",
    "%d %B %Y",
    "%d/%m/%Y",
    "%Y-%m-%d",
)

# Fields whose change indicates a real event update (bumping ICS SEQUENCE).
CONTENT_FIELDS = (
    "date",
    "time",
    "title",
    "description",
    "category",
    "event_url",
    "ticket_label",
    "ticket_url",
    "sold_out",
)


@dataclass
class ScrapedEvent:
    id: str
    event_id: str
    date: str  # YYYY-MM-DD
    time: str  # HH:MM or "" when TBC
    title: str
    description: str
    category: str
    event_url: str
    ticket_label: str
    ticket_url: str
    sold_out: bool


def clean_text(text: str) -> str:
    """Decode HTML entities and collapse extraneous whitespace."""
    unescaped = html.unescape(text)
    return re.sub(r"\s+", " ", unescaped).strip()


def normalize_url(href: str | None) -> str:
    """Resolve relative/protocol-relative Wembley URLs; drop javascript: links."""
    if not href:
        return ""
    cleaned = href.strip()
    if not cleaned or cleaned.lower().startswith("javascript:") or cleaned == "#":
        return ""
    if cleaned.startswith("//"):
        return f"https:{cleaned}"
    return urllib.parse.urljoin(WEMBLEY_BASE_URL, cleaned)


def parse_event_date(raw_date: str) -> str:
    """Parse a date string like '05 Dec 2026' into ISO 'YYYY-MM-DD'."""
    cleaned = clean_text(raw_date)
    # Strip ordinal suffixes like 1st, 2nd, 3rd, 4th if ever used
    cleaned = re.sub(r"\b(\d{1,2})(st|nd|rd|th)\b", r"\1", cleaned, flags=re.IGNORECASE)
    for fmt in DATE_FORMATS:
        try:
            return dt.datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f"Unrecognized event date format: {raw_date!r}")


def normalize_time(raw_time: str) -> str:
    """Normalize time string; return '' for TBC or empty values."""
    cleaned = clean_text(raw_time)
    if not cleaned or cleaned.upper() in {"TBC", "TBA", "TBD", "N/A", "-"}:
        return ""
    return cleaned


class WembleyEventsParser(HTMLParser):
    """Stdlib HTMLParser for https://www.wembleystadium.com/events."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.categories: dict[str, str] = dict(DEFAULT_CATEGORY_MAP)
        self.raw_cards: list[dict[str, Any]] = []

        # Category <select id="events"> tracking
        self._in_events_select = False
        self._current_option_val: str | None = None
        self._option_buf: list[str] = []

        # Event card tracking
        self._card_depth = 0
        self._card: dict[str, Any] | None = None
        self._content_depth = 0
        self._in_small_text = False
        self._in_h2 = False
        self._in_p = False
        self._in_ticket_span = False
        self._buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        classes = set(attr_map.get("class", "").split())

        if tag == "select" and attr_map.get("id") == "events":
            self._in_events_select = True
            return

        if self._in_events_select and tag == "option":
            self._current_option_val = attr_map.get("value", "").strip()
            self._option_buf = []
            return

        if tag == "div" and "fa-filter-content__item" in classes and self._card is None:
            self._card_depth = 1
            self._card = {
                "event_day_id": attr_map.get("data-eventdayid", "").strip(),
                "event_id": attr_map.get("data-eventid", "").strip(),
                "category_ids": attr_map.get("data-events", "").strip(),
                "sold_out": attr_map.get("data-soldout", "").strip().lower() == "true",
                "small_texts": [],
                "title": "",
                "description": "",
                "event_url": "",
                "ticket_url": "",
                "ticket_label": "",
            }
            return

        if self._card is None:
            return

        if tag == "div":
            self._card_depth += 1
            if "fa-content-promo__content" in classes and self._content_depth == 0:
                self._content_depth = 1
            elif self._content_depth > 0:
                self._content_depth += 1

        if self._content_depth > 0:
            if tag == "span" and "small-text" in classes:
                self._in_small_text = True
                self._buf = []
            elif tag == "h2":
                self._in_h2 = True
                self._buf = []
            elif tag == "p":
                self._in_p = True
                self._buf = []
            elif tag == "a" and "fa-content-promo__block-link" in classes:
                if not self._card["event_url"]:
                    self._card["event_url"] = attr_map.get("href", "")

        if tag == "a":
            if "findoutmore_ga4" in classes and not self._card["event_url"]:
                self._card["event_url"] = attr_map.get("href", "")
            elif attr_map.get("id", "").startswith("btn-"):
                self._card["ticket_url"] = attr_map.get("href", "")
        elif tag == "span" and attr_map.get("id", "").startswith("sp-"):
            self._in_ticket_span = True
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        if self._in_events_select:
            if tag == "option" and self._current_option_val is not None:
                label = clean_text("".join(self._option_buf))
                if self._current_option_val and self._current_option_val != "0" and label:
                    self.categories[self._current_option_val.upper()] = label
                self._current_option_val = None
                self._option_buf = []
            elif tag == "select":
                self._in_events_select = False
            return

        if self._card is None:
            return

        if self._in_small_text and tag == "span":
            self._card["small_texts"].append(clean_text("".join(self._buf)))
            self._in_small_text = False
            self._buf = []
        elif self._in_h2 and tag == "h2":
            self._card["title"] = clean_text("".join(self._buf))
            self._in_h2 = False
            self._buf = []
        elif self._in_p and tag == "p":
            if not self._card["description"]:
                self._card["description"] = clean_text("".join(self._buf))
            self._in_p = False
            self._buf = []
        elif self._in_ticket_span and tag == "span":
            self._card["ticket_label"] = clean_text("".join(self._buf))
            self._in_ticket_span = False
            self._buf = []

        if tag == "div":
            if self._content_depth > 0:
                self._content_depth -= 1
            self._card_depth -= 1
            if self._card_depth == 0:
                self.raw_cards.append(self._card)
                self._card = None

    def handle_data(self, data: str) -> None:
        if self._current_option_val is not None:
            self._option_buf.append(data)
        elif self._in_small_text or self._in_h2 or self._in_p or self._in_ticket_span:
            self._buf.append(data)


def fetch_html(url: str = WEMBLEY_EVENTS_URL, timeout: int = 30, retries: int = 2) -> str:
    """Fetch HTML from Wembley Stadium with simple retry on transient failures."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-GB,en;q=0.9",
        },
    )
    last_err: Exception | None = None
    for attempt in range(retries + 1):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")
        except (urllib.error.URLError, TimeoutError) as exc:
            last_err = exc
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Failed to fetch {url}: {last_err}") from last_err


def _resolve_category(raw_ids: str, categories: dict[str, str]) -> str:
    if not raw_ids:
        return ""
    names: list[str] = []
    for token in re.split(r"[\s,|]+", raw_ids):
        key = token.strip().upper()
        if key and key in categories and categories[key] not in names:
            names.append(categories[key])
    return ", ".join(names)


def _fallback_event_id(date_iso: str, title: str) -> str:
    digest = hashlib.sha256(f"{date_iso}|{title.lower()}".encode("utf-8")).hexdigest()
    return f"fallback-{digest[:16]}"


def parse_events_html(html_text: str) -> list[ScrapedEvent]:
    """Parse event cards from Wembley Stadium's events page HTML."""
    parser = WembleyEventsParser()
    parser.feed(html_text)
    parser.close()

    events: list[ScrapedEvent] = []
    for card in parser.raw_cards:
        title = card["title"]
        small_texts = [t for t in card["small_texts"] if t]
        if not title or not small_texts:
            continue

        try:
            date_iso = parse_event_date(small_texts[0])
        except ValueError:
            continue

        event_time = normalize_time(small_texts[1]) if len(small_texts) > 1 else ""
        uid = card["event_day_id"] or _fallback_event_id(date_iso, title)
        category = _resolve_category(card["category_ids"], parser.categories)
        event_url = normalize_url(card["event_url"])
        ticket_url = normalize_url(card["ticket_url"])
        ticket_label = card["ticket_label"]
        sold_out = bool(card["sold_out"]) or ticket_label.lower() == "sold out"

        events.append(
            ScrapedEvent(
                id=uid,
                event_id=card["event_id"],
                date=date_iso,
                time=event_time,
                title=title,
                description=card["description"],
                category=category,
                event_url=event_url,
                ticket_label=ticket_label,
                ticket_url=ticket_url,
                sold_out=sold_out,
            )
        )

    return events


def _base_title(title: str) -> tuple[str, bool]:
    """Return (normalized_base_title, is_sub_listing)."""
    stripped = SUB_LISTING_SUFFIX_RE.sub("", title).strip()
    is_sub = stripped != title.strip()
    normalized = re.sub(r"\s+", " ", stripped).lower()
    return normalized, is_sub


def deduplicate_events(events: list[ScrapedEvent]) -> list[ScrapedEvent]:
    """Remove same-day sub-listings (e.g. 'Away Supporters') and exact duplicates."""
    by_date: dict[str, list[ScrapedEvent]] = {}
    for ev in events:
        by_date.setdefault(ev.date, []).append(ev)

    result: list[ScrapedEvent] = []
    for date_iso in sorted(by_date):
        day_events = by_date[date_iso]
        primary_bases = {
            base for ev in day_events for base, is_sub in [_base_title(ev.title)] if not is_sub
        }

        seen_bases: dict[str, ScrapedEvent] = {}
        for ev in day_events:
            base, is_sub = _base_title(ev.title)
            if is_sub and base in primary_bases:
                # Drop redundant Away Supporters / sub-listing when main event exists.
                continue

            existing = seen_bases.get(base)
            if existing is None:
                seen_bases[base] = ev
            else:
                # Prefer non-sub-listing, or one with a known time / ticket URL.
                existing_score = (
                    0 if _base_title(existing.title)[1] else 1,
                    1 if existing.time else 0,
                    1 if existing.ticket_url else 0,
                )
                candidate_score = (
                    0 if is_sub else 1,
                    1 if ev.time else 0,
                    1 if ev.ticket_url else 0,
                )
                if candidate_score > existing_score:
                    seen_bases[base] = ev

        result.extend(seen_bases.values())

    result.sort(key=lambda e: (e.date, e.time or "99:99", e.title.lower(), e.id))
    return result


def load_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    """Load persisted event cache from JSON."""
    if not cache_path.exists():
        return {}
    data = json.loads(cache_path.read_text(encoding="utf-8"))
    events = data.get("events", {})
    if not isinstance(events, dict):
        return {}
    return events


def save_cache(cache_path: Path, cached_events: dict[str, dict[str, Any]]) -> None:
    """Write deterministic JSON event cache."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = dict(
        sorted(
            cached_events.items(),
            key=lambda kv: (kv[1]["date"], kv[1]["title"].lower(), kv[0]),
        )
    )
    payload = {
        "schema_version": 1,
        "events": ordered,
    }
    cache_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )


def merge_with_cache(
    scraped: list[ScrapedEvent],
    cached: dict[str, dict[str, Any]],
    *,
    now_utc: dt.datetime,
    today_london: dt.date,
    removal_threshold: int = 3,
) -> dict[str, dict[str, Any]]:
    """Merge freshly scraped events with cached history.

    - Past events are always preserved.
    - Existing unchanged events keep their original last_updated & sequence so
      output remains byte-for-byte deterministic.
    - Future events missing for `removal_threshold` consecutive scrapes are pruned.
    """
    now_iso = now_utc.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    merged: dict[str, dict[str, Any]] = {}
    scraped_by_id = {ev.id: ev for ev in scraped}

    for uid, ev in scraped_by_id.items():
        ev_dict = asdict(ev)
        prev = cached.get(uid)
        if prev is None:
            merged[uid] = {
                **ev_dict,
                "sequence": 0,
                "first_seen": now_iso,
                "last_updated": now_iso,
                "missed_scrapes": 0,
            }
        else:
            changed = any(prev.get(field) != ev_dict[field] for field in CONTENT_FIELDS)
            if changed:
                merged[uid] = {
                    **ev_dict,
                    "sequence": int(prev.get("sequence", 0)) + 1,
                    "first_seen": prev.get("first_seen", now_iso),
                    "last_updated": now_iso,
                    "missed_scrapes": 0,
                }
            else:
                merged[uid] = {
                    **prev,
                    "missed_scrapes": 0,
                }

    for uid, prev in cached.items():
        if uid in scraped_by_id:
            continue
        ev_date = dt.date.fromisoformat(prev["date"])
        if ev_date < today_london:
            # Retain past events in calendar history.
            merged[uid] = dict(prev)
        else:
            missed = int(prev.get("missed_scrapes", 0)) + 1
            if missed < removal_threshold:
                updated = dict(prev)
                updated["missed_scrapes"] = missed
                merged[uid] = updated

    return merged


def escape_ics_text(text: str) -> str:
    """Escape text values according to RFC 5545 Section 3.3.11."""
    escaped = text.replace("\\", "\\\\")
    escaped = escaped.replace("\r\n", "\n").replace("\r", "\n")
    escaped = escaped.replace(";", r"\;")
    escaped = escaped.replace(",", r"\,")
    escaped = escaped.replace("\n", r"\n")
    return escaped


def fold_ics_line(line: str, max_octets: int = 75) -> str:
    """Fold a single ICS content line at <= 75 UTF-8 octets (RFC 5545 Section 3.1)."""
    if len(line.encode("utf-8")) <= max_octets:
        return line

    parts: list[str] = []
    current: list[str] = []
    current_bytes = 0
    limit = max_octets

    for ch in line:
        ch_bytes = len(ch.encode("utf-8"))
        if current and current_bytes + ch_bytes > limit:
            parts.append("".join(current))
            current = [ch]
            current_bytes = ch_bytes
            # Continuation lines start with a single space (1 octet).
            limit = max_octets - 1
        else:
            current.append(ch)
            current_bytes += ch_bytes

    if current:
        parts.append("".join(current))

    return "\r\n ".join(parts)


def format_event_summary(ev: dict[str, Any]) -> str:
    """Format summary as 'Wembley: <Title> (<Time>)' or 'Wembley: <Title>'."""
    title = ev["title"]
    ev_time = ev.get("time", "")
    if ev_time:
        return f"Wembley: {title} ({ev_time})"
    return f"Wembley: {title}"


def format_event_description(ev: dict[str, Any]) -> str:
    """Build clean multi-line notes for the calendar event."""
    lines: list[str] = []
    if ev.get("description"):
        lines.append(ev["description"])
        lines.append("")

    time_display = f"{ev['time']} (UK)" if ev.get("time") else "TBC"
    lines.append(f"Start Time: {time_display}")

    if ev.get("category"):
        lines.append(f"Category: {ev['category']}")

    if ev.get("sold_out"):
        lines.append("Status: Sold out")
    elif ev.get("ticket_url"):
        raw_label = ev.get("ticket_label") or "Tickets"
        label = raw_label.title() if raw_label.isupper() else raw_label
        lines.append(f"{label}: {ev['ticket_url']}")
    elif ev.get("ticket_label"):
        raw_label = ev["ticket_label"]
        label = raw_label.title() if raw_label.isupper() else raw_label
        lines.append(f"Status: {label}")

    if ev.get("event_url"):
        lines.append(f"More Info: {ev['event_url']}")

    lines.append(f"Source: {WEMBLEY_EVENTS_URL}")
    return "\n".join(lines)


def iso_to_dtstamp(iso_ts: str) -> str:
    """Convert 'YYYY-MM-DDTHH:MM:SSZ' to RFC 5545 'YYYYMMDDTHHMMSSZ'."""
    parsed = dt.datetime.strptime(iso_ts, "%Y-%m-%dT%H:%M:%SZ")
    return parsed.strftime("%Y%m%dT%H%M%SZ")


def build_ics(cached_events: dict[str, dict[str, Any]]) -> str:
    """Generate an RFC 5545 compliant iCalendar (.ics) document."""
    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//Wembley Stadium Events Calendar//wembley-cal//EN",
        "CALSCALE:GREGORIAN",
        "METHOD:PUBLISH",
        f"NAME:{escape_ics_text(CALENDAR_NAME)}",
        f"X-WR-CALNAME:{escape_ics_text(CALENDAR_NAME)}",
        f"DESCRIPTION:{escape_ics_text(CALENDAR_DESC)}",
        f"X-WR-CALDESC:{escape_ics_text(CALENDAR_DESC)}",
        "X-WR-TIMEZONE:Europe/London",
        "REFRESH-INTERVAL;VALUE=DURATION:PT6H",
        "X-PUBLISHED-TTL:PT6H",
    ]

    ordered_events = sorted(
        cached_events.values(),
        key=lambda e: (e["date"], e.get("time") or "99:99", e["title"].lower(), e["id"]),
    )

    for ev in ordered_events:
        start_date = dt.date.fromisoformat(ev["date"])
        end_date = start_date + dt.timedelta(days=1)

        vevent = [
            "BEGIN:VEVENT",
            f"UID:{ev['id']}@wembleystadium.com",
            f"DTSTAMP:{iso_to_dtstamp(ev['last_updated'])}",
            f"DTSTART;VALUE=DATE:{start_date.strftime('%Y%m%d')}",
            f"DTEND;VALUE=DATE:{end_date.strftime('%Y%m%d')}",
            f"SUMMARY:{escape_ics_text(format_event_summary(ev))}",
            f"LOCATION:{escape_ics_text(VENUE_LOCATION)}",
            f"DESCRIPTION:{escape_ics_text(format_event_description(ev))}",
        ]
        if ev.get("event_url"):
            vevent.append(f"URL:{ev['event_url']}")
        if ev.get("category"):
            vevent.append(f"CATEGORIES:{escape_ics_text(ev['category'])}")
        vevent.extend(
            [
                "TRANSP:TRANSPARENT",
                "STATUS:CONFIRMED",
                f"SEQUENCE:{int(ev.get('sequence', 0))}",
                "END:VEVENT",
            ]
        )
        lines.extend(vevent)

    lines.append("END:VCALENDAR")
    folded = [fold_ics_line(line) for line in lines]
    return "\r\n".join(folded) + "\r\n"


def render_landing_page(
    cached_events: dict[str, dict[str, Any]],
    *,
    today_london: dt.date,
    ics_filename: str = "wembley-events.ics",
) -> str:
    """Render a clean, self-contained GitHub Pages subscription page."""
    all_events = sorted(
        cached_events.values(),
        key=lambda e: (e["date"], e.get("time") or "99:99", e["title"].lower()),
    )
    upcoming = [e for e in all_events if dt.date.fromisoformat(e["date"]) >= today_london]
    past_count = len(all_events) - len(upcoming)

    latest_update = max(
        (e["last_updated"] for e in all_events),
        default="",
    )
    updated_label = latest_update.replace("T", " ").replace("Z", " UTC") if latest_update else "—"

    rows_html: list[str] = []
    for ev in upcoming:
        d = dt.date.fromisoformat(ev["date"])
        date_fmt = d.strftime("%a, %d %b %Y")
        time_badge = html.escape(ev["time"]) if ev.get("time") else "TBC"
        cat_badge = html.escape(ev["category"]) if ev.get("category") else "Event"
        title_esc = html.escape(ev["title"])
        desc_esc = html.escape(ev.get("description", ""))
        url_esc = html.escape(ev.get("event_url") or WEMBLEY_EVENTS_URL)
        sold_badge = '<span class="badge badge-soldout">Sold out</span>' if ev.get("sold_out") else ""

        rows_html.append(
            f"""          <li>
            <div class="event-date">
              <span class="date-main">{date_fmt}</span>
              <span class="time-pill">{time_badge}</span>
            </div>
            <div class="event-body">
              <div class="event-header">
                <a href="{url_esc}" target="_blank" rel="noopener noreferrer">{title_esc}</a>
                <span class="badge">{cat_badge}</span>
                {sold_badge}
              </div>
              {f'<p class="event-desc">{desc_esc}</p>' if desc_esc else ''}
            </div>
          </li>"""
        )

    events_list_html = (
        "\n".join(rows_html)
        if rows_html
        else '          <li class="empty">No upcoming events currently listed.</li>'
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(CALENDAR_NAME)}</title>
  <style>
    :root {{
      --bg: #f8fafc;
      --surface: #ffffff;
      --text: #0f172a;
      --muted: #475569;
      --border: #e2e8f0;
      --accent: #b91c1c;
      --accent-hover: #991b1b;
      --pill-bg: #f1f5f9;
      --soldout-bg: #fee2e2;
      --soldout-text: #991b1b;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0b1120;
        --surface: #111827;
        --text: #f8fafc;
        --muted: #94a3b8;
        --border: #1e293b;
        --accent: #ef4444;
        --accent-hover: #dc2626;
        --pill-bg: #1e293b;
        --soldout-bg: #450a0a;
        --soldout-text: #fca5a5;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      padding: 2rem 1rem 4rem;
    }}
    main {{
      max-width: 780px;
      margin: 0 auto;
    }}
    .hero {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 1.75rem;
      margin-bottom: 1.5rem;
    }}
    h1 {{
      margin: 0 0 0.5rem;
      font-size: 1.75rem;
      letter-spacing: -0.02em;
    }}
    .subtitle {{
      margin: 0 0 1.25rem;
      color: var(--muted);
    }}
    .actions {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.75rem;
      margin-bottom: 1.25rem;
    }}
    .btn {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      padding: 0.65rem 1.1rem;
      border-radius: 10px;
      font-weight: 600;
      font-size: 0.95rem;
      text-decoration: none;
      border: 1px solid var(--border);
      background: var(--surface);
      color: var(--text);
      cursor: pointer;
      transition: background 0.15s ease, border-color 0.15s ease;
    }}
    .btn:hover {{
      background: var(--pill-bg);
    }}
    .btn-primary {{
      background: var(--accent);
      border-color: var(--accent);
      color: #ffffff;
    }}
    .btn-primary:hover {{
      background: var(--accent-hover);
      border-color: var(--accent-hover);
    }}
    .url-box {{
      display: flex;
      gap: 0.5rem;
      align-items: center;
      background: var(--pill-bg);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 0.5rem 0.75rem;
      font-size: 0.85rem;
    }}
    .url-box code {{
      flex: 1;
      overflow-x: auto;
      white-space: nowrap;
      color: var(--text);
    }}
    .meta {{
      margin-top: 1rem;
      font-size: 0.85rem;
      color: var(--muted);
      display: flex;
      flex-wrap: wrap;
      gap: 1rem;
    }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 16px;
      padding: 1.5rem 1.75rem;
    }}
    .card h2 {{
      margin: 0 0 1rem;
      font-size: 1.2rem;
    }}
    ul.events {{
      list-style: none;
      padding: 0;
      margin: 0;
    }}
    ul.events li {{
      display: grid;
      grid-template-columns: 165px 1fr;
      gap: 1rem;
      padding: 0.9rem 0;
      border-top: 1px solid var(--border);
    }}
    ul.events li:first-child {{
      border-top: none;
      padding-top: 0;
    }}
    .event-date {{
      display: flex;
      flex-direction: column;
      gap: 0.25rem;
      align-items: flex-start;
    }}
    .date-main {{
      font-weight: 600;
      font-size: 0.92rem;
    }}
    .time-pill, .badge {{
      display: inline-block;
      font-size: 0.75rem;
      font-weight: 600;
      padding: 0.15rem 0.5rem;
      border-radius: 999px;
      background: var(--pill-bg);
      color: var(--muted);
    }}
    .badge-soldout {{
      background: var(--soldout-bg);
      color: var(--soldout-text);
    }}
    .event-header {{
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 0.5rem;
    }}
    .event-header a {{
      font-weight: 600;
      color: var(--text);
      text-decoration: none;
    }}
    .event-header a:hover {{
      text-decoration: underline;
    }}
    .event-desc {{
      margin: 0.3rem 0 0;
      font-size: 0.9rem;
      color: var(--muted);
    }}
    footer {{
      margin-top: 1.5rem;
      text-align: center;
      font-size: 0.82rem;
      color: var(--muted);
    }}
    footer a {{ color: inherit; }}
    @media (max-width: 600px) {{
      ul.events li {{
        grid-template-columns: 1fr;
        gap: 0.4rem;
      }}
      .event-date {{
        flex-direction: row;
        align-items: center;
      }}
    }}
  </style>
</head>
<body>
  <main>
    <section class="hero">
      <h1>{html.escape(CALENDAR_NAME)}</h1>
      <p class="subtitle">
        Auto-updating all-day calendar feed for events at Wembley Stadium.
        Shows at the top of Apple Calendar, Google Calendar, and Outlook without blocking your availability.
      </p>
      <div class="actions">
        <a id="apple-sub" class="btn btn-primary" href="{ics_filename}">Subscribe in Apple Calendar</a>
        <a id="google-sub" class="btn" href="{ics_filename}" target="_blank" rel="noopener noreferrer">Add to Google Calendar</a>
        <a class="btn" href="{ics_filename}" download>Download .ics</a>
      </div>
      <div class="url-box">
        <code id="feed-url">{ics_filename}</code>
        <button id="copy-btn" class="btn" type="button" style="padding: 0.35rem 0.7rem; font-size: 0.82rem;">Copy URL</button>
      </div>
      <div class="meta">
        <span>Upcoming: <strong>{len(upcoming)}</strong></span>
        <span>Archived past events: <strong>{past_count}</strong></span>
        <span>Last event change: <strong>{html.escape(updated_label)}</strong></span>
      </div>
    </section>

    <section class="card">
      <h2>Upcoming Events</h2>
      <ul class="events">
{events_list_html}
      </ul>
    </section>

    <footer>
      Event data sourced from <a href="{WEMBLEY_EVENTS_URL}" target="_blank" rel="noopener noreferrer">wembleystadium.com/events</a>.
      Refreshed automatically every 6 hours via GitHub Actions.
    </footer>
  </main>

  <script>
    (function () {{
      var icsUrl = new URL("{ics_filename}", window.location.href).href;
      var webcalUrl = icsUrl.replace(/^https?:\\/\\//i, "webcal://");
      document.getElementById("feed-url").textContent = icsUrl;
      if (/^https?:/i.test(window.location.protocol)) {{
        document.getElementById("apple-sub").href = webcalUrl;
        document.getElementById("google-sub").href =
          "https://calendar.google.com/calendar/r?cid=" + encodeURIComponent(webcalUrl);
      }}
      var copyBtn = document.getElementById("copy-btn");
      copyBtn.addEventListener("click", function () {{
        navigator.clipboard.writeText(icsUrl).then(function () {{
          copyBtn.textContent = "Copied!";
          setTimeout(function () {{ copyBtn.textContent = "Copy URL"; }}, 1800);
        }});
      }});
    }})();
  </script>
</body>
</html>
"""


def run(args: argparse.Namespace) -> int:
    if args.input_html:
        raw_html = Path(args.input_html).read_text(encoding="utf-8")
    else:
        raw_html = fetch_html(args.url)

    scraped_raw = parse_events_html(raw_html)
    scraped = deduplicate_events(scraped_raw)

    cache_path = Path(args.cache)
    cached = load_cache(cache_path)

    now_utc = dt.datetime.now(dt.timezone.utc)
    today_london = now_utc.astimezone(LONDON_TZ).date()

    has_cached_future = any(
        dt.date.fromisoformat(e["date"]) >= today_london for e in cached.values()
    )
    if not scraped and has_cached_future and not args.allow_empty:
        print(
            "ERROR: Scraped 0 events from Wembley Stadium while cached future events exist. "
            "Aborting to prevent accidental data loss.",
            file=sys.stderr,
        )
        return 1

    merged = merge_with_cache(
        scraped,
        cached,
        now_utc=now_utc,
        today_london=today_london,
    )

    save_cache(cache_path, merged)

    ics_path = Path(args.ics)
    ics_path.parent.mkdir(parents=True, exist_ok=True)
    ics_content = build_ics(merged)
    ics_path.write_bytes(ics_content.encode("utf-8"))

    if args.html:
        html_path = Path(args.html)
        html_path.parent.mkdir(parents=True, exist_ok=True)
        html_content = render_landing_page(
            merged,
            today_london=today_london,
            ics_filename=ics_path.name,
        )
        html_path.write_text(html_content, encoding="utf-8")

    print(
        f"Scraped {len(scraped_raw)} listings -> {len(scraped)} deduplicated events -> "
        f"{len(merged)} total events in {ics_path}"
    )
    return 0


def build_arg_parser() -> argparse.ArgumentParser:
    root = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=WEMBLEY_EVENTS_URL, help="Wembley events URL")
    parser.add_argument("--input-html", help="Read HTML from a local file instead of fetching")
    parser.add_argument(
        "--cache",
        default=str(root / "data" / "events.json"),
        help="Path to persistent event cache JSON",
    )
    parser.add_argument(
        "--ics",
        default=str(root / "docs" / "wembley-events.ics"),
        help="Path to write generated .ics calendar",
    )
    parser.add_argument(
        "--html",
        default=str(root / "docs" / "index.html"),
        help="Path to write GitHub Pages landing page",
    )
    parser.add_argument(
        "--allow-empty",
        action="store_true",
        help="Allow writing even when 0 events are scraped",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    return run(args)


if __name__ == "__main__":
    raise SystemExit(main())
