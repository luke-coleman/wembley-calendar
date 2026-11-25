#!/usr/bin/env python3
"""Unit tests for Wembley Stadium calendar scraper and ICS generator."""

from __future__ import annotations

import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import update_calendar as uc  # noqa: E402

SAMPLE_HTML = """
<html>
<body>
<select id="events" class="filter-data">
  <option value="0">All events</option>
  <option value="B89CDC5F-38F6-4644-AD80-7C58F916555F">Football</option>
  <option value="83AC3CBC-B9D4-4EFA-BCED-1AEFB3317C47">Concerts</option>
</select>
<div class="fa-filter-content">
  <div class="col-sm-4 fa-filter-content__item"
       data-date="December"
       data-events="B89CDC5F-38F6-4644-AD80-7C58F916555F"
       data-eventId="ev-1"
       data-eventDayId="day-1"
       data-soldout="False">
    <div class="fa-content-promo__content">
      <div class="col-xs-6"><span class="small-text">05 Dec 2026</span></div>
      <div class="col-xs-6"><span class="small-text">17:30</span></div>
      <h2>England v Ukraine</h2>
      <p>European champions under the arch, live; with fireworks!</p>
      <a href="/events/2026/England-Women-v-Ukraine" class="fa-content-promo__block-link">Find Out More</a>
    </div>
    <div class="ws-event-cta-wrap">
      <a id="btn-day-1" href="//ticketing.wembleystadium.com/performance/123">
        <span id="sp-day-1">Buy Tickets</span>
      </a>
    </div>
  </div>

  <div class="col-sm-4 fa-filter-content__item"
       data-date="December"
       data-events="B89CDC5F-38F6-4644-AD80-7C58F916555F"
       data-eventId="ev-1-away"
       data-eventDayId="day-1-away"
       data-soldout="False">
    <div class="fa-content-promo__content">
      <div class="col-xs-6"><span class="small-text">05 Dec 2026</span></div>
      <div class="col-xs-6"><span class="small-text">17:30</span></div>
      <h2>England v Ukraine - Away Supporters</h2>
      <p>Away section tickets.</p>
      <a href="/events/2026/England-Women-v-Ukraine---Away-Supporters" class="fa-content-promo__block-link">Find Out More</a>
    </div>
  </div>

  <div class="col-sm-4 fa-filter-content__item"
       data-date="June"
       data-events="83AC3CBC-B9D4-4EFA-BCED-1AEFB3317C47"
       data-eventId="ev-2"
       data-eventDayId="day-2"
       data-soldout="True">
    <div class="fa-content-promo__content">
      <div class="col-xs-6"><span class="small-text">18 Jun 2027</span></div>
      <div class="col-xs-6"><span class="small-text">TBC</span></div>
      <h2>Sam Fender</h2>
      <p>Proper Massive Stadium Tour &#39;27</p>
      <a href="/events/2027/Sam-Fender" class="fa-content-promo__block-link">Find Out More</a>
    </div>
    <div class="ws-event-cta-wrap">
      <a id="btn-day-2" href="javascript:void(0)">
        <span id="sp-day-2">Sold out</span>
      </a>
    </div>
  </div>
</div>
</body>
</html>
"""


class TestWembleyCalendar(unittest.TestCase):
    def test_parse_and_deduplicate(self) -> None:
        raw = uc.parse_events_html(SAMPLE_HTML)
        self.assertEqual(len(raw), 3)

        deduped = uc.deduplicate_events(raw)
        self.assertEqual(len(deduped), 2)

        match, concert = deduped
        self.assertEqual(match.id, "day-1")
        self.assertEqual(match.date, "2026-12-05")
        self.assertEqual(match.time, "17:30")
        self.assertEqual(match.category, "Football")
        self.assertEqual(
            match.event_url,
            "https://www.wembleystadium.com/events/2026/England-Women-v-Ukraine",
        )
        self.assertEqual(
            match.ticket_url,
            "https://ticketing.wembleystadium.com/performance/123",
        )
        self.assertFalse(match.sold_out)

        self.assertEqual(concert.id, "day-2")
        self.assertEqual(concert.date, "2027-06-18")
        self.assertEqual(concert.time, "")
        self.assertEqual(concert.description, "Proper Massive Stadium Tour '27")
        self.assertEqual(concert.category, "Concerts")
        self.assertEqual(concert.ticket_url, "")
        self.assertTrue(concert.sold_out)

    def test_merge_preserves_past_and_bumps_sequence_on_change(self) -> None:
        t0 = dt.datetime(2026, 11, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
        t1 = dt.datetime(2026, 12, 10, 12, 0, 0, tzinfo=dt.timezone.utc)

        events_initial = uc.deduplicate_events(uc.parse_events_html(SAMPLE_HTML))
        cache = uc.merge_with_cache(
            events_initial,
            {},
            now_utc=t0,
            today_london=dt.date(2026, 11, 25),
        )
        self.assertEqual(len(cache), 2)
        self.assertEqual(cache["day-2"]["sequence"], 0)
        self.assertEqual(cache["day-2"]["last_updated"], "2026-11-25T12:00:00Z")

        # Re-merge unchanged: timestamps and sequence must stay deterministic
        cache_same = uc.merge_with_cache(
            events_initial,
            cache,
            now_utc=t1,
            today_london=dt.date(2026, 11, 26),
        )
        self.assertEqual(cache_same["day-2"]["sequence"], 0)
        self.assertEqual(cache_same["day-2"]["last_updated"], "2026-11-25T12:00:00Z")

        # After 2026-12-05 passes, match drops off live page and concert gets a start time
        updated_concert = uc.ScrapedEvent(
            id="day-2",
            event_id="ev-2",
            date="2027-06-18",
            time="18:30",
            title="Sam Fender",
            description="Proper Massive Stadium Tour '27",
            category="Concerts",
            event_url="https://www.wembleystadium.com/events/2027/Sam-Fender",
            ticket_label="Sold out",
            ticket_url="",
            sold_out=True,
        )
        cache_after = uc.merge_with_cache(
            [updated_concert],
            cache_same,
            now_utc=t1,
            today_london=dt.date(2026, 12, 10),
        )
        # Past match is retained!
        self.assertIn("day-1", cache_after)
        # Updated concert bumped sequence and timestamp
        self.assertEqual(cache_after["day-2"]["time"], "18:30")
        self.assertEqual(cache_after["day-2"]["sequence"], 1)
        self.assertEqual(cache_after["day-2"]["last_updated"], "2026-12-10T12:00:00Z")

    def test_ics_all_day_format_and_folding(self) -> None:
        t0 = dt.datetime(2026, 11, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
        events = uc.deduplicate_events(uc.parse_events_html(SAMPLE_HTML))
        cache = uc.merge_with_cache(
            events,
            {},
            now_utc=t0,
            today_london=dt.date(2026, 11, 25),
        )
        ics = uc.build_ics(cache)

        # Must use CRLF line endings
        self.assertTrue(ics.endswith("\r\n"))
        self.assertNotIn("\n", ics.replace("\r\n", ""))

        # Every folded physical line must be <= 75 UTF-8 octets
        for physical_line in ics.split("\r\n"):
            self.assertLessEqual(
                len(physical_line.encode("utf-8")),
                75,
                f"Line exceeds 75 octets: {physical_line!r}",
            )

        # Unfold to verify logical lines
        unfolded = ics.replace("\r\n ", "")
        self.assertIn("DTSTART;VALUE=DATE:20261205\r\n", unfolded)
        self.assertIn("DTEND;VALUE=DATE:20261206\r\n", unfolded)
        self.assertIn("SUMMARY:Wembley: England v Ukraine (17:30)\r\n", unfolded)
        self.assertIn("SUMMARY:Wembley: Sam Fender\r\n", unfolded)
        self.assertIn("TRANSP:TRANSPARENT\r\n", unfolded)
        self.assertIn("UID:day-1@wembleystadium.com\r\n", unfolded)
        # Semicolon and comma escaped in DESCRIPTION
        self.assertIn(r"live\; with fireworks!", unfolded)

    def test_fold_multibyte_utf8(self) -> None:
        # Ensure folding never breaks a multi-byte UTF-8 character
        line = "SUMMARY:" + ("🏟️" * 30)
        folded = uc.fold_ics_line(line)
        for part in folded.split("\r\n"):
            self.assertLessEqual(len(part.encode("utf-8")), 75)
        self.assertEqual(folded.replace("\r\n ", ""), line)


if __name__ == "__main__":
    unittest.main()
