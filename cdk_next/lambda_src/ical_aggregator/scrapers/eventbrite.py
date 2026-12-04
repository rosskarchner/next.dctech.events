"""Events from any Eventbrite organizer, for groups with `eventbrite_group`.

Reads the organizer's profile page (https://www.eventbrite.com/o/{id}) and
parses the upcoming events out of its embedded __NEXT_DATA__ JSON. The old
/org/{id}/showmore/ JSON endpoint answers 403 to non-browser requests from
anywhere; the profile page renders the same data server-side and is
reachable from AWS (spiked 2026-12-04, next_dctech_events-vij.4).

Ported from dctech-scrapercollcection's EventbriteScraper, which only ever
ran for Refresh DC (organizer 1039770801).
"""
import json
import re
from datetime import datetime
from typing import List, Optional
from zoneinfo import ZoneInfo

from .base import BaseScraper, Event, ScraperError, is_dmv_event

ORGANIZER_ID_RE = re.compile(r'^\d{4,20}$')

NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)


class EventbriteScraper(BaseScraper):
    """Upcoming events of one Eventbrite organizer."""

    def __init__(self, organizer_id: str, organizer_name: str = 'Eventbrite'):
        organizer_id = str(organizer_id).strip()
        if not ORGANIZER_ID_RE.match(organizer_id):
            raise ScraperError(f'invalid Eventbrite organizer id {organizer_id!r}')
        self.organizer_id = organizer_id
        self.name = organizer_name
        self.url = f'https://www.eventbrite.com/o/{organizer_id}'

    def keep(self, event: Event) -> bool:
        """DMV events, plus events with no venue (online or TBA).

        The group was chosen because it is local, so a missing venue is not
        a reason to drop an event; the old pipeline made the same exception
        for Refresh DC. calgen marks online ones location_type=virtual.
        """
        return not event.location or event.location == 'Online' or is_dmv_event(event)

    def scrape(self) -> List[Event]:
        print(f'Scraping organizer page: {self.url}')
        content = self.fetch_source(self.url)

        match = NEXT_DATA_RE.search(content.decode('utf-8', errors='ignore'))
        if not match:
            raise ScraperError(f'{self.name}: no __NEXT_DATA__ on {self.url} (layout change?)')
        try:
            page_props = json.loads(match.group(1)).get('props', {}).get('pageProps', {})
        except json.JSONDecodeError as e:
            raise ScraperError(f'{self.name}: unreadable __NEXT_DATA__ on {self.url}: {e}') from e

        if page_props.get('upcomingEventsFailed'):
            raise ScraperError(f'{self.name}: Eventbrite failed to load events for organizer '
                               f'{self.organizer_id}')
        if 'upcomingEvents' not in page_props:
            raise ScraperError(f'{self.name}: no upcomingEvents on {self.url} (layout change?)')
        if page_props.get('hasMoreUpcoming'):
            print(f'Warning: organizer {self.organizer_id} has more upcoming events than its '
                  'page shows; pagination is not implemented, so some may be missing')

        events = []
        for raw in page_props.get('upcomingEvents') or []:
            try:
                event = self._parse_event(raw)
            except Exception as e:  # one odd event must not sink the rest
                print(f'Error parsing event: {e}')
                continue
            if event:
                events.append(event)
        print(f'Found {len(events)} upcoming events from {self.name}')
        return events

    def _parse_event(self, raw: dict) -> Optional[Event]:
        if raw.get('is_cancelled'):
            return None
        title = raw.get('name', '')
        if not title:
            return None
        start = _combine_date_time(raw.get('start_date'), raw.get('start_time'))
        if not start:
            return None
        end = _combine_date_time(raw.get('end_date'), raw.get('end_time')) or start
        tz = _zone(raw.get('timezone'))
        if tz:  # local wall times in the event's own zone
            start, end = (d.replace(tzinfo=tz) if isinstance(d, datetime) else d
                          for d in (start, end))

        location = ''
        venue = raw.get('primary_venue')
        if venue:
            venue_name = venue.get('name', '')
            venue_addr = (venue.get('address') or {}).get('localized_address_display', '')
            location = ', '.join(part for part in (venue_name, venue_addr) if part)
        elif raw.get('is_online_event'):
            location = 'Online'

        return Event(
            title=title,
            start_date=start,
            end_date=end,
            location=location,
            description=(raw.get('summary') or '')[:500],
            url=raw.get('url', ''),
        )


def _zone(name):
    try:
        return ZoneInfo(name) if name else None
    except Exception:
        return None


def _combine_date_time(date_str: Optional[str], time_str: Optional[str]):
    """Eventbrite's separate local date/time fields: a datetime when a time
    is known, otherwise just the date."""
    if not date_str:
        return None
    try:
        if time_str:
            return datetime.strptime(f'{date_str} {time_str}', '%Y-%m-%d %H:%M:%S')
        return datetime.strptime(date_str, '%Y-%m-%d').date()
    except ValueError:
        return None
