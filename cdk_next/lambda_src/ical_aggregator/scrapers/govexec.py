"""Scraper for GovExec's events calendar (events.govexec.com).

Washington Technology's /events/ page now redirects here: GovExec Media
lists its brands' events (Washington Technology, FCW, Nextgov, City & State,
...) and partners' events on one page. Most are webinars or New York and
Pennsylvania events; the DMV filter keeps the in-person DC-area ones.

Each event is an <a class="card"> holding the date ("Thursday, December 10",
no year), a time range ("8 AM - 5:30 PM EST"), the name and a location badge.
"""
import re
from datetime import date, datetime, timedelta
from typing import List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from bs4 import BeautifulSoup

from .base import BaseScraper, Event, ScraperError

TIME_RE = re.compile(r'(\d{1,2})(?::(\d{2}))?\s*([AP]M)', re.I)


class GovExecEventsScraper(BaseScraper):
    name = "GovExec Events"
    url = "https://events.govexec.com/"

    def scrape(self) -> List[Event]:
        print(f"Fetching events page: {self.url}")
        soup = BeautifulSoup(self.fetch_source(self.url), "html.parser")
        names = soup.find_all(class_="calendar-event-name")
        if not names:
            raise ScraperError(f"{self.name}: no event cards on {self.url} (layout change?)")

        events, seen = [], set()
        today = date.today()
        for name_el in names:
            try:
                event = self._parse_card(name_el, today)
            except Exception as e:  # one odd card must not sink the rest
                print(f"Error parsing card: {e}")
                continue
            if not event:
                continue
            key = (event.title, event.start_date, event.url)
            if key in seen:  # the featured strip repeats listed events
                continue
            seen.add(key)
            events.append(event)
        print(f"Found {len(events)} events from {self.name}")
        return events

    def _parse_card(self, name_el, today: date) -> Optional[Event]:
        card = name_el.find_parent("a") or name_el.find_parent(class_="card")
        if card is None:
            return None
        title = name_el.get_text(" ", strip=True)
        url = _clean_url(card.get("href", "")) if card.name == "a" else ""
        date_el = card.find(class_="calendar-event-date")
        if not (title and url and date_el):
            return None
        day = _infer_date(date_el.get_text(" ", strip=True), today)
        if not day:
            return None
        loc_el = card.find(class_="calendar-event-location")
        location = loc_el.get_text(" ", strip=True) if loc_el else ""

        start = end = day
        time_text = " ".join(s.get_text(" ", strip=True) for s in card.find_all("span")
                             if not s.get("class"))
        times = TIME_RE.findall(time_text)
        if times:
            start = datetime.combine(day, _to_time(times[0]))
            end = datetime.combine(day, _to_time(times[1])) if len(times) > 1 else start
        return Event(title=title, start_date=start, end_date=end,
                     location=location, url=url)


def _to_time(match):
    hour, minute, ampm = match
    return datetime.strptime(f"{hour}:{minute or '00'} {ampm.upper()}", "%I:%M %p").time()


def _infer_date(text: str, today: date) -> Optional[date]:
    """'Thursday, December 10' -> the next such date on or after (roughly)
    today, preferring the year whose weekday matches the printed one."""
    m = re.search(r'(?:(\w+day),\s*)?([A-Za-z]+)\s+(\d{1,2})(?:,\s*(\d{4}))?', text)
    if not m:
        return None
    weekday, month, dom, year = m.groups()
    years = [int(year)] if year else [today.year, today.year + 1]
    candidates = []
    for y in years:
        for fmt in ("%B %d %Y", "%b %d %Y"):
            try:
                candidates.append(datetime.strptime(f"{month} {dom} {y}", fmt).date())
                break
            except ValueError:
                continue
    if not year:
        candidates = [d for d in candidates if d >= today - timedelta(days=7)]
    if weekday:
        matching = [d for d in candidates if d.strftime("%A").lower() == weekday.lower()]
        candidates = matching or candidates
    return candidates[0] if candidates else None


def _clean_url(url: str) -> str:
    """Drop GovExec's ?p=ge-events-... placement tag, which differs between
    the featured and listed copies of one event."""
    parts = urlsplit(url.strip())
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if k != "p"])
    return urlunsplit(parts._replace(query=query))
