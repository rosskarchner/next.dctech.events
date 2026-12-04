"""Scraper for AFCEA events."""
from bs4 import BeautifulSoup
from datetime import datetime, time
from typing import List, Optional, Tuple
from urllib.parse import urlparse
from zoneinfo import ZoneInfo
import re
from icalendar import Calendar as ICalCalendar
from .base import BaseScraper, Event, is_dmv_event


class AfceaScraper(BaseScraper):
    """Scraper for AFCEA events."""

    # Maximum number of pages to scrape as a safety limit to prevent infinite loops
    # AFCEA currently has ~12 pages, so 50 provides a generous buffer
    MAX_PAGES = 50

    EASTERN = ZoneInfo("America/New_York")

    HEADERS = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
    }

    # A start/end pair: "4:30 pm - 7:00 pm", "11:15am thru 1:00pm", and also
    # "7:30-10:30pm" or "7-9 pm", where only the end time says am/pm.
    TIME_RANGE_RE = re.compile(
        r'(\d{1,2}(?::\d{2})?)\s*([AaPp]\.?[Mm]\.?)?\s*(?:-|–|—|~|to|thru)\s*'
        r'(\d{1,2}(?::\d{2})?)\s*([AaPp]\.?[Mm]\.?)'
    )
    # Matches a single time, e.g. "1:00 PM" in "1:00 PM ET"
    SINGLE_TIME_RE = re.compile(r'(\d{1,2}:\d{2}\s*[AaPp]\.?[Mm]\.?)')

    name = "AFCEA"
    url = "https://www.afcea.org/events"

    # AFCEA's DC-area chapters. A listing names its organizing chapter, which
    # is a better guide than the location: Hampton Roads events often give
    # just "VA" as theirs.
    LOCAL_CHAPTERS = {
        'Washington DC Chapter', 'Northern Virginia Chapter', 'Belvoir Chapter',
        'Bethesda Chapter', 'Central Maryland Chapter', 'Quantico-Potomac Chapter',
        'Southern Maryland Chapter', 'Aberdeen Chapter', 'Fort Meade Chapter',
    }

    def keep(self, event: Event) -> bool:
        chapter = getattr(event, 'chapter', '')
        if chapter and chapter.endswith('Chapter') and chapter not in self.LOCAL_CHAPTERS:
            return False
        return is_dmv_event(event)

    def _fetch_url(self, url: str, headers: dict) -> bytes:
        return self.fetch(url, headers)

    def scrape(self) -> List[Event]:
        """Scrape events from every page of the AFCEA listing.

        Every listing page goes through fetch_source, so one unreadable page
        fails the whole scrape (keeping the group's existing events) rather
        than silently dropping that page's events.
        """
        events = []
        headers = self.HEADERS
        page_num = 0

        while page_num < self.MAX_PAGES:
            page_url = self.url if page_num == 0 else f"{self.url}?page={page_num}"
            print(f"Scraping page {page_num + 1}: {page_url}")

            content = self.fetch_source(page_url, headers)
            soup = BeautifulSoup(content, 'html.parser')

            # Try multiple selectors based on AFCEA's structure
            event_items = soup.find_all('div', class_=re.compile('event-listing|event-item|event'))
            if not event_items:
                event_items = soup.find_all('div', class_=re.compile('calendar|cal-item'))
            if not event_items:
                event_items = soup.find_all('article')
            if not event_items:
                event_items = soup.find_all('div', class_='views-row')
            if not event_items:
                event_items = soup.find_all('div', class_=re.compile('view-content|content|list'))

            page_event_count = 0
            for item in event_items:
                try:
                    event = self._parse_event_item(item)
                    if event:
                        events.append(event)
                        page_event_count += 1
                except Exception as e:
                    print(f"Error parsing event item: {e}")
                    continue

            print(f"Found {page_event_count} events on page {page_num + 1}")

            pager = soup.find('nav', class_='pager')
            next_link = pager.find('a', rel='next') if pager else None
            if not (next_link and next_link.get('href')):
                break
            page_num += 1

        print(f"Found {len(events)} total events from {self.name} across {page_num + 1} pages")
        return events

    def _parse_event_item(self, item) -> Event:
        """Parse a single event item from the HTML."""
        # Extract title
        title_elem = item.find(['h1', 'h2', 'h3', 'h4'], class_=re.compile('title|heading|event-title|name'))
        if not title_elem:
            title_elem = item.find(['h1', 'h2', 'h3', 'h4'])
        
        if not title_elem:
            # Sometimes title is in a link
            title_elem = item.find('a', class_=re.compile('title|heading'))
        
        if not title_elem:
            return None
        
        title = title_elem.get_text(strip=True)
        
        # Skip if title doesn't look like an event
        if not title or len(title) < 5:
            return None
        
        # Extract date
        date_elem = item.find('time')
        if not date_elem:
            date_elem = item.find(class_=re.compile('date|time|event-date'))
        
        date_str = None
        if date_elem:
            date_str = date_elem.get_text(strip=True)
            # Also check for datetime attribute
            if not date_str and date_elem.get('datetime'):
                date_str = date_elem.get('datetime')
        
        if not date_str:
            # Look for date patterns in the entire item text
            text = item.get_text()
            # Match various date formats including short dates like "2/6"
            date_patterns = [
                r'(\w+\s+\d{1,2},?\s+\d{4})',  # February 6, 2026
                r'(\d{1,2}/\d{1,2}/\d{2,4})',   # 2/6/2026 or 2/6/26
                r'(\d{1,2}/\d{1,2})',           # 2/6
                r'(\w+\s+\d{1,2})',             # February 6
            ]
            for pattern in date_patterns:
                date_match = re.search(pattern, text)
                if date_match:
                    date_str = date_match.group(1)
                    break
        
        if not date_str:
            return None
        
        # Parse date
        start_date = self._parse_date(date_str)
        if not start_date:
            return None
        
        # Extract location
        location = ""
        location_elem = item.find(class_=re.compile('location|venue|address|event-location'))
        if location_elem:
            location = location_elem.get_text(strip=True)
        else:
            # Look for common location patterns
            text = item.get_text()
            location_patterns = [
                r'(Reston[,\s]*VA)',
                r'(Arlington[,\s]*VA)',
                r'(Washington[,\s]*DC)',
                r'(NOVA)',
            ]
            for pattern in location_patterns:
                location_match = re.search(pattern, text, re.IGNORECASE)
                if location_match:
                    location = location_match.group(1)
                    break
        
        # Extract URL
        url = ""
        link_elem = item.find('a', href=True)
        if link_elem:
            url = link_elem['href']
            if url.startswith('/'):
                url = 'https://www.afcea.org' + url
        
        # Extract description
        description = ""
        desc_elem = item.find(class_=re.compile('description|summary|body|event-description'))
        if desc_elem:
            description = desc_elem.get_text(strip=True)[:500]  # Limit to 500 chars

        # Find a real time-of-day if one exists, rather than assuming midnight.
        # Prefer the listing page's own time text, then fall back to fetching
        # the precise time from the event's Swoogo page. If neither is
        # available, keep just the date rather than fabricating a time.
        end_date = start_date
        time_range = self._extract_time_range(item)
        if time_range:
            start_time, end_time = time_range
            start_date = datetime.combine(start_date.date(), start_time)
            end_date = datetime.combine(start_date.date(), end_time) if end_time else start_date
        elif url and 'swoogo.com' in url:
            swoogo_times = self._fetch_swoogo_times(url)
            if swoogo_times:
                start_date, end_date = swoogo_times
            else:
                start_date = start_date.date()
                end_date = start_date
        else:
            start_date = start_date.date()
            end_date = start_date

        event = Event(
            title=title,
            start_date=start_date,
            end_date=end_date,
            location=location,
            description=description,
            url=url
        )
        chapter_elem = item.find(class_='field--name-chapter')
        event.chapter = chapter_elem.get_text(' ', strip=True) if chapter_elem else ''
        return event
    
    def _extract_time_range(self, item) -> Optional[Tuple[time, Optional[time]]]:
        """Look for an explicit time-of-day on the listing page itself, e.g.
        '4:30 pm - 7:00 pm', '11:15am thru 1:00pm', or '1:00 PM ET'."""
        time_elem = item.find(class_=re.compile('field--name-time'))
        if not time_elem:
            return None

        text = time_elem.get_text(' ', strip=True)

        match = self.TIME_RANGE_RE.search(text)
        if match:
            start_num, start_ampm, end_num, end_ampm = match.groups()
            end_time = self._parse_time(f"{end_num} {end_ampm}")
            start_time = self._parse_time(f"{start_num} {start_ampm or end_ampm}")
            if start_time and end_time and not start_ampm and start_time > end_time:
                # "11:00-1:00pm" means 11 am, not 11 pm
                start_time = self._parse_time(f"{start_num} am")
            if start_time:
                return start_time, end_time
            return None

        match = self.SINGLE_TIME_RE.search(text)
        if match:
            start_time = self._parse_time(match.group(1))
            if start_time:
                return start_time, None

        return None

    @staticmethod
    def _parse_time(time_str: str) -> Optional[time]:
        """Parse '8:30 am', '8:30am', '8:30 a.m.' or '8 pm' into a time."""
        cleaned = time_str.strip().upper().replace('.', '')
        # strptime requires whitespace between the time and AM/PM
        cleaned = re.sub(r'(\d)\s*([AP]M)', r'\1 \2', cleaned)
        for fmt in ('%I:%M %p', '%I %p'):
            try:
                return datetime.strptime(cleaned, fmt).time()
            except ValueError:
                continue
        return None

    def _fetch_swoogo_times(self, event_url: str) -> Optional[Tuple[datetime, datetime]]:
        """Follow a Swoogo event page to its 'add to calendar' ICS export to
        get a precise start/end time, since Swoogo listing pages often omit
        the time-of-day entirely. Returns naive Eastern-time datetimes, or
        None if a precise time can't be determined.
        """
        try:
            content = self._fetch_url(event_url, self.HEADERS)
            text = content.decode('utf-8', errors='ignore')

            match = re.search(r'eventId=(\d+)', text)
            if not match:
                return None
            event_id = match.group(1)

            parsed_url = urlparse(event_url)
            ics_url = (
                f"{parsed_url.scheme}://{parsed_url.netloc}"
                f"/frontend/add-to-calendar/ics?eventId={event_id}&type=&objectId="
            )
            ics_content = self._fetch_url(ics_url, self.HEADERS)

            calendar = ICalCalendar.from_ical(ics_content)
            for component in calendar.walk('VEVENT'):
                dtstart = component.get('dtstart')
                if not dtstart:
                    continue

                start = dtstart.dt
                dtend = component.get('dtend')
                end = dtend.dt if dtend else start

                if isinstance(start, datetime):
                    start = start.astimezone(self.EASTERN).replace(tzinfo=None)
                if isinstance(end, datetime):
                    end = end.astimezone(self.EASTERN).replace(tzinfo=None)

                return start, end
        except Exception as e:
            print(f"Could not fetch precise time from {event_url}: {e}")

        return None

    def _parse_date(self, date_str: str) -> datetime:
        """Parse date string to datetime object."""
        date_str = date_str.strip()
        
        # If year is missing, assume current year or next year
        current_year = datetime.now().year
        
        # Common date formats
        formats = [
            '%B %d, %Y',  # February 6, 2026
            '%b %d, %Y',  # Feb 6, 2026
            '%B %d %Y',   # February 6 2026
            '%b %d %Y',   # Feb 6 2026
            '%m/%d/%Y',   # 2/6/2026
            '%m/%d/%y',   # 2/6/26
            '%Y-%m-%d',   # 2026-02-06
        ]
        
        for fmt in formats:
            try:
                return datetime.strptime(date_str, fmt)
            except ValueError:
                continue
        
        # Try without year and add current/next year
        formats_no_year = [
            '%B %d',  # February 6
            '%b %d',  # Feb 6
            '%m/%d',  # 2/6
        ]
        
        for fmt in formats_no_year:
            try:
                parsed = datetime.strptime(date_str, fmt)
                # Add year
                result = parsed.replace(year=current_year)
                # If date is in the past, use next year
                if result < datetime.now():
                    result = result.replace(year=current_year + 1)
                return result
            except ValueError:
                continue
        
        # Try to extract date from longer strings
        for pattern in [r'(\w+ \d{1,2},? \d{4})', r'(\d{1,2}/\d{1,2}(?:/\d{2,4})?)']:
            match = re.search(pattern, date_str)
            if match:
                extracted = match.group(1)
                return self._parse_date(extracted)
        
        return None
