"""Shared pieces for the in-repo event scrapers.

Ported from the retired dctech-scrapercollcection repo (scrapers/base_scraper.py,
feed_generator.py and scrape.py's is_dmv_event), with one deliberate change:
a scraper whose source cannot be read RAISES instead of returning an empty
list. The aggregator prunes a group's vanished events after every successful
run, so "fetch failed" must never look like "every event was cancelled".
Per-event parse problems are still skipped one event at a time.
"""
import re
from abc import ABC, abstractmethod
from datetime import date, datetime
from typing import List, Optional, Union
from zoneinfo import ZoneInfo

import icalendar
from calgen.ssrf_guard import safe_get

# Scrapers store naive datetimes meaning DC local time. Same zone the old
# feed_generator stamped on them before publishing the .ics.
EVENT_TIMEZONE = ZoneInfo("America/New_York")

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/128.0.0.0 Safari/537.36"
    )
}


class ScraperError(Exception):
    """The source could not be read; keep the group's existing events."""


class Event:
    """One scraped event.

    start_date/end_date are a `date` when only the day is known, or a
    `datetime` (naive = DC local time) when a real time is known.
    """

    def __init__(self, title: str, start_date: Union[date, datetime], location: str = "",
                 description: str = "", url: str = "",
                 end_date: Optional[Union[date, datetime]] = None):
        self.title = title
        self.start_date = start_date
        self.end_date = end_date or start_date
        self.location = location
        self.description = description
        self.url = url

    def __repr__(self):
        return f"Event(title={self.title!r}, date={self.start_date}, location={self.location!r})"


class BaseScraper(ABC):
    """A named source of events. Subclasses set `name` and `url`."""

    name: str = ""
    url: str = ""
    # The old pipeline dropped every scraped event outside DC/MD/VA.
    dmv_only: bool = True

    def keep(self, event: "Event") -> bool:
        """Whether a scraped event belongs on the site (the DMV filter)."""
        return not self.dmv_only or is_dmv_event(event)

    @abstractmethod
    def scrape(self) -> List[Event]:
        """Return the source's events; raise ScraperError if it can't be read."""

    def fetch(self, url: str, headers: Optional[dict] = None) -> bytes:
        """GET a page through calgen's SSRF guard (detail URLs come from
        scraped pages, so they are not trusted)."""
        resp = safe_get(url, headers=headers or BROWSER_HEADERS, timeout=30)
        resp.raise_for_status()
        return resp.content

    def fetch_source(self, url: str, headers: Optional[dict] = None) -> bytes:
        """fetch() for the page the whole scrape depends on: any failure
        becomes ScraperError so the run keeps the existing events."""
        try:
            return self.fetch(url, headers)
        except Exception as e:
            raise ScraperError(f"{self.name}: could not read {url}: {e}") from e


_DMV_PATTERNS = [re.compile(p) for p in (
    r'\bDC\b',
    r'\bD\.C\.\b',
    r'\bMD\b',
    r'\bVA\b',
    r'\bMARYLAND\b',
    r'\bVIRGINIA\b',
    r'\bWASHINGTON,?\s*D\.?C\.?\b',
    r'\bDISTRICT\s+OF\s+COLUMBIA\b',
)]


# Virginia is mostly not the DC area. Cities that come up in scraped
# listings (AFCEA's Hampton Roads chapter, mostly) and are clearly not.
_FAR_VIRGINIA = re.compile(
    r'\b(NORFOLK|VIRGINIA BEACH|CHESAPEAKE|HAMPTON|NEWPORT NEWS|PORTSMOUTH|SUFFOLK|'
    r'WILLIAMSBURG|YORKTOWN|RICHMOND|CHARLOTTESVILLE|ROANOKE|BLACKSBURG|LYNCHBURG|'
    r'HARRISONBURG|DAHLGREN)\b\s*,?\s*(VA|VIRGINIA)\b')


def is_dmv_event(event: Event) -> bool:
    """True if the event's location names DC, Maryland or Virginia (but not
    one of the far-off Virginia cities above)."""
    if not event.location:
        return False
    location = event.location.upper()
    if _FAR_VIRGINIA.search(location):
        return False
    return any(p.search(location) for p in _DMV_PATTERNS)


def _localize(dt):
    if isinstance(dt, datetime) and dt.tzinfo is None:
        return dt.replace(tzinfo=EVENT_TIMEZONE)
    return dt


def to_calendar(events: List[Event], scraper_name: str) -> icalendar.Calendar:
    """Build the calendar the old repo published as {name}.ics.

    It is serialized and parsed back so calgen sees exactly what it parsed
    from the GitHub Pages feed, which keeps event GUIDs unchanged across the
    move. UIDs follow the old feed_generator, though calgen keys events on
    date/time/title/url rather than UID.
    """
    import hashlib

    cal = icalendar.Calendar()
    cal.add('prodid', f'-//DC Tech Events - {scraper_name}//EN')
    cal.add('version', '2.0')
    cal.add('x-wr-calname', f'{scraper_name} Events')
    cal.add('x-wr-timezone', str(EVENT_TIMEZONE))
    for event in events:
        ve = icalendar.Event()
        ve.add('summary', event.title)
        ve.add('dtstart', _localize(event.start_date))
        ve.add('dtend', _localize(event.end_date))
        if event.location:
            ve.add('location', event.location)
        if event.description:
            ve.add('description', event.description)
        if event.url:
            ve.add('url', event.url)
        uid_source = f"{event.start_date.isoformat()}|{event.url or ''}|{scraper_name}"
        ve.add('uid', f"{hashlib.sha256(uid_source.encode('utf-8')).hexdigest()}@dctech-events")
        ve.add('dtstamp', datetime.now(EVENT_TIMEZONE))
        cal.add_component(ve)
    return icalendar.Calendar.from_ical(cal.to_ical())
