# Wembley Stadium Events Calendar

An auto-updating iCalendar (`.ics`) feed of events at **Wembley Stadium, London**, scraped directly from [wembleystadium.com/events](https://www.wembleystadium.com/events) and published via GitHub Actions + GitHub Pages.

## Features

- **All-day calendar banners**: Each event is an all-day event (`DTSTART;VALUE=DATE` / `DTEND;VALUE=DATE`) so it pins cleanly to the top of Apple Calendar, Google Calendar, and Outlook.
- **Marked as Free**: Uses `TRANSP:TRANSPARENT` so Wembley events stay visible without blocking your availability.
- **Clear titles & rich notes**: Formatted as `Wembley: <Event> (<Time>)` when start time is confirmed (e.g., `Wembley: England v Ukraine (17:30)`) or `Wembley: <Event>` when `TBC`, with event description, category, start time, ticket status/link, and Wembley event URL in the notes.
- **Smart deduplication**: Filters out duplicate sub-listings on the same day (such as `Away Supporters` pages).
- **Retains past events**: Keeps previously seen events in `data/events.json` so past dates stay on your calendar after Wembley drops them from Upcoming Events.
- **Zero dependencies**: Pure Python 3 standard library — fast, reliable GitHub Actions runs every 6 hours, committing only when events actually change.

## Subscribe

- **Subscription page**: https://luke-coleman.github.io/wembley-calendar/
- **Apple Calendar (`webcal://`)**: `webcal://luke-coleman.github.io/wembley-calendar/wembley-events.ics`
- **Calendar feed (`https://`)**: `https://luke-coleman.github.io/wembley-calendar/wembley-events.ics`

### How to Add to Your Calendar App

- **Apple Calendar (macOS / iPhone / iPad)**: Open [the subscription page](https://luke-coleman.github.io/wembley-calendar/) and tap **Subscribe in Apple Calendar**, or in Apple Calendar choose **File → New Calendar Subscription…** (macOS) / **Calendars → Add Calendar → Add Subscription Calendar** (iOS) and paste the `webcal://` or `https://` URL. Set auto-refresh to **Every Day** or **Every Hour**.
- **Google Calendar**: Open [the subscription page](https://luke-coleman.github.io/wembley-calendar/) and click **Add to Google Calendar**, or go to **Other calendars → + → From URL** and paste `https://luke-coleman.github.io/wembley-calendar/wembley-events.ics`.
- **Outlook**: Go to **Add calendar → Subscribe from web** and paste `https://luke-coleman.github.io/wembley-calendar/wembley-events.ics`.

## Local Usage & Testing

```bash
# Run unit tests
python3 -m unittest discover -s tests -v

# Scrape live Wembley events and regenerate data/events.json, docs/wembley-events.ics, and docs/index.html
python3 scripts/update_calendar.py
```
