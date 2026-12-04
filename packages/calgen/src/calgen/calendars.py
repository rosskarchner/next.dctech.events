#!/usr/bin/env python3
"""Fetch a group's iCal feed and extract its events.

The iCal Aggregator Lambda calls fetch_ical_and_extract_events directly,
seeding the cache files below from DynamoDB first and persisting the results
back afterwards. There is no site-wide refresh entry point here — the
aggregator owns iteration over groups.
"""
import os
import icalendar
import requests
import json
import pytz
import hashlib
from datetime import datetime, timedelta, timezone
import re
import recurring_ical_events

from calgen.site_config import get_config
from calgen.event_utils import _normalize_title
from calgen.location_utils import normalize_location
from calgen.ssrf_guard import UnsafeURLError, safe_get
from calgen.json_ld import (
    is_json_ld_host, parse_event_json_ld, cache_entry as json_ld_cache_entry,
)

# Cancellation markers organisers put in a title when their platform has no
# STATUS field to set, or when they want it visible in a listing. Deliberately
# only *decorated* forms: a bare substring match would drop "How to Cancel Your
# Subscription" and any talk about cancellation policy. Seen in the wild as
# "*** Cancelled ***" on an Eventbrite feed (next_dctech_events-kqt).
_CANCELLED_IN_TITLE = (
    re.compile(r'\*+\s*cancell?ed\s*\*+', re.I),          # *** Cancelled ***
    re.compile(r'[\[(]\s*cancell?ed\s*[\])]', re.I),       # [CANCELLED], (canceled)
    re.compile(r'^\s*cancell?ed\s*[:\-\u2013\u2014]', re.I),   # CANCELLED: Foo
    re.compile(r'[:\-\u2013\u2014]\s*cancell?ed\s*$', re.I),   # Foo - CANCELLED
)


def title_says_cancelled(title):
    """Whether a title carries a decorated cancellation marker."""
    text = str(title or '')
    return any(pattern.search(text) for pattern in _CANCELLED_IN_TITLE)


def ical_says_cancelled(component):
    """Whether the VEVENT's own STATUS property says CANCELLED.

    The iCal standard's answer, and the cheap one: no page fetch, no scraping,
    works for every feed that bothers to set it. Until now cancellation was
    detected only by scraping schema.org eventStatus off the event page, which
    needs a URL, a reachable page, and JSON-LD on it — three ways to miss.
    """
    status = component.get('status')
    return str(status or '').strip().upper() == 'CANCELLED'


config = get_config()
timezone_name = config.get('timezone', 'US/Eastern')
local_tz = pytz.timezone(timezone_name)

_site_name = config.get('site_name', 'calgen')
_base_url = config.get('base_url', 'https://example.com')
USER_AGENT = config.get('user_agent', f'{_site_name}/1.0 (+{_base_url})')

DATA_DIR = '_data'
CACHE_DIR = '_cache'
ICAL_CACHE_DIR = os.path.join(CACHE_DIR, 'ical')
JSON_LD_CACHE_DIR = os.path.join(CACHE_DIR, 'json-ld')

# How far ahead to keep events. Feeds routinely publish recurring series
# years out; without a bound the site listed events into 2029.
HORIZON_DAYS = 180


def event_link(component, group=None):
    """The URL an iCal event links to on the site.

    The feed's URL property ends up in an href, so anything but http(s) --
    javascript: in particular -- is ignored in favor of the first link in
    the description, then the group's website.
    """
    url_field = str(component.get('url') or '').strip()
    if re.match(r'https?://', url_field, re.I):
        return url_field
    desc = str(component.get('description', ''))
    url_match = re.search(r'https?://[^\s<>"]+|www\.[^\s<>"]+', desc)
    if url_match:
        return url_match.group(0)
    return group.get('website', '') if group else ''


def _ensure_dirs():
    os.makedirs(ICAL_CACHE_DIR, exist_ok=True)
    os.makedirs(JSON_LD_CACHE_DIR, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)


def should_fetch(meta_data, group_id):
    last_fetch = meta_data.get('last_fetch')
    if last_fetch:
        last_fetch_time = datetime.fromisoformat(last_fetch)
        if datetime.now(timezone.utc) - last_fetch_time < timedelta(hours=4):
            print(f"Data for {group_id} was fetched less than 4 hours ago, using cached version")
            return False
    return True


def fetch_json_ld_data(url):
    """Fetch JSON-LD metadata from a URL (Meetup- and Luma-aware).

    Luma's iCal LOCATION field is always the event's own luma.com/lu.ma URL,
    never real venue text (see fetch_ical_and_extract_events's virtual-keyword
    fallback below), so a Luma virtual event is only detectable by fetching
    the event page's schema.org JSON-LD — eventAttendanceMode and a
    VirtualLocation location, the same shape Meetup emits, which is why this
    function's existing parsing works unchanged once the domain is allowed
    through.
    """
    if not is_json_ld_host(url):
        return {'title': None, 'is_virtual': False, 'location': None}

    url_hash = hashlib.md5(url.encode('utf-8'), usedforsecurity=False).hexdigest()
    cache_file = os.path.join(JSON_LD_CACHE_DIR, f"{url_hash}.json")

    if os.path.exists(cache_file):
        cached = json.load(open(cache_file))
        cached.setdefault('location', None)
        if 'cancelled' in cached:
            return cached

    # A failed or Event-less fetch is cached too (as the defaults), so a page
    # that blocks us is not re-fetched every run. fetched_at is what lets the
    # MCP server's check_event_source replace an entry with a newer read —
    # and _persist_jsonld_cache keep that newer read — without one, cached
    # entries were effectively permanent (next_dctech_events-ba5).
    parsed = None
    try:
        resp = safe_get(url, headers={'User-Agent': USER_AGENT}, timeout=10)
        if resp.status_code == 200:
            parsed = parse_event_json_ld(resp.text)
    except Exception as e:
        print(f"Error fetching JSON-LD for {url}: {e}")

    result = json_ld_cache_entry(parsed)
    with open(cache_file, 'w') as f:
        json.dump(result, f)
    return result


def events_from_calendar(cal, group_id, group=None):
    """Turn a parsed icalendar.Calendar into calgen event dicts.

    The parsing half of fetch_ical_and_extract_events, split out so the
    aggregator's in-repo scrapers (which build a Calendar in memory) get
    exactly the same treatment as a fetched feed: the same window, title
    and location normalization, cancellation checks, JSON-LD enrichment
    and virtual detection, and so the same event GUIDs.
    """
    group_name = group.get('name') if group else group_id
    if group_name is None:
        group_name = str(cal.get('x-wr-calname', '')) or None

    # The window opens at local midnight today, not "now": an event stays
    # in the cache for the whole of its day, even after it has started or
    # ended. Comparing starts to "now" made every event drop out of the
    # cache at the first aggregator run after it began, and the aggregator
    # then deleted it as if cancelled (next_dctech_events-ax3 follow-up).
    today_local = datetime.now(local_tz).date()
    start_dt = local_tz.localize(
        datetime.combine(today_local, datetime.min.time())).astimezone(timezone.utc)
    end_dt = start_dt + timedelta(days=HORIZON_DAYS)

    events = []

    def _append_event_data(event):
        dtstart = event.get('dtstart').dt
        dtend = event.get('dtend')
        dtend = dtend.dt if dtend else None
        end_date_str = ''
        end_time_str = ''
        if isinstance(dtstart, datetime):
            dtstart_utc = dtstart.astimezone(timezone.utc)
            # Judged by when it ends, so an event under way since an
            # earlier day (a multi-day conference) is kept too.
            last_utc = (dtend.astimezone(timezone.utc)
                        if isinstance(dtend, datetime) else dtstart_utc)
            if last_utc < start_dt or dtstart_utc > end_dt:
                return
            dt_local = dtstart.astimezone(local_tz)
            date_str = dt_local.strftime('%Y-%m-%d')
            time_str = dt_local.strftime('%H:%M')
            if time_str == '00:00':
                time_str = ''
            if isinstance(dtend, datetime):
                dt_end_local = dtend.astimezone(local_tz)
                end_date_str = dt_end_local.strftime('%Y-%m-%d')
                end_time_str = dt_end_local.strftime('%H:%M')
        else:
            # All-day: DTEND is exclusive (RFC 5545), so a one-day event
            # on the 30th ends "the 31st". Store its real last day, or
            # it would show as continuing onto the next day.
            last_day = dtstart
            if dtend is not None and not isinstance(dtend, datetime) and dtend > dtstart:
                last_day = dtend - timedelta(days=1)
            if last_day < today_local or dtstart > end_dt.date():
                return
            date_str = dtstart.strftime('%Y-%m-%d')
            time_str = ''
            if last_day > dtstart:
                end_date_str = last_day.strftime('%Y-%m-%d')

        title = _normalize_title(str(event.get('summary', 'Untitled Event')))
        if ical_says_cancelled(event):
            print(f"  Skipping cancelled event (STATUS): {title}")
            return
        if title_says_cancelled(title):
            print(f"  Skipping cancelled event (title): {title}")
            return
        event_url = event_link(event, group)

        is_virtual = False
        # Normalized here rather than downstream so the tidy value is what
        # gets cached, rendered, and compared — Meetup doubles the trailing
        # "City, ST" on most of its feeds (next_dctech_events-8so).
        ical_location = normalize_location(str(event.get('location', '')))
        resolved_location = ical_location
        if event_url:
            ld_data = fetch_json_ld_data(event_url)
            if ld_data.get('cancelled'):
                print(f"  Skipping cancelled event: {title}")
                return
            if ld_data.get('title'):
                title = _normalize_title(ld_data['title'])
            is_virtual = ld_data.get('is_virtual', False)
            if not ical_location and ld_data.get('location'):
                resolved_location = normalize_location(ld_data['location'])

        if not is_virtual:
            virtual_keywords = ['virtual', 'online', 'remote', 'zoom', 'webinar', 'livestream', 'live stream', 'internet']
            is_virtual = any(kw in resolved_location.lower() for kw in virtual_keywords)

        event_data = {
            'title': title,
            'date': date_str,
            'time': time_str,
            'end_date': end_date_str,
            'end_time': end_time_str,
            'url': event_url,
            'location': resolved_location,
            'description': str(event.get('description', '')),
            'group': group_name,
            'group_id': group_id,
            'location_type': 'virtual' if is_virtual else 'physical',
        }

        event_categories = set(group.get('categories', []) if group else [])
        ical_categories = event.get('categories')
        if ical_categories:
            if not isinstance(ical_categories, list):
                ical_categories = [ical_categories]
            for cat in ical_categories:
                if hasattr(cat, 'to_ical'):
                    val = cat.to_ical().decode('utf-8')
                    for c in val.split(','):
                        c_clean = c.strip()
                        if c_clean:
                            event_categories.add(c_clean)
                elif isinstance(cat, str):
                    for c in cat.split(','):
                        c_clean = c.strip()
                        if c_clean:
                            event_categories.add(c_clean)

        event_data['categories'] = list(event_categories)
        events.append(event_data)

    for vevent in cal.walk('VEVENT'):
        if vevent.get('rrule'):
            recurring_cal = icalendar.Calendar()
            recurring_cal.add_component(vevent)
            for expanded_event in recurring_ical_events.of(recurring_cal).between(start_dt, end_dt):
                _append_event_data(expanded_event)
        else:
            _append_event_data(vevent)
    return events


# group_id -> why its last fetch failed. fetch_ical_and_extract_events falls
# back to the cached events on failure, so its return value cannot say a
# feed is broken; callers that want to notice (the iCal aggregator's source
# health) read this instead. A fetch that reaches the feed clears the entry.
FETCH_ERRORS = {}


def fetch_ical_and_extract_events(url, group_id, group=None):
    try:
        print(f"Fetching iCal feed from {url}")
        _ensure_dirs()
        cache_file = os.path.join(ICAL_CACHE_DIR, f"{group_id}.json")
        cache_meta_file = os.path.join(ICAL_CACHE_DIR, f"{group_id}.meta")

        headers = {'User-Agent': USER_AGENT}
        meta_data = {}

        if os.path.exists(cache_meta_file):
            try:
                with open(cache_meta_file, 'r') as f:
                    meta_data = json.load(f)
                if not should_fetch(meta_data, group_id):
                    if os.path.exists(cache_file):
                        with open(cache_file, 'r') as f:
                            return json.load(f)
                    return None
                if 'etag' in meta_data:
                    headers['If-None-Match'] = meta_data['etag']
            except Exception as meta_err:
                print(f"Metadata read error: {meta_err}")

        response = safe_get(url, headers=headers, timeout=30)

        if response.status_code == 304:
            FETCH_ERRORS.pop(group_id, None)
            print(f"  No changes for {group_id}")
            if os.path.exists(cache_file):
                with open(cache_file, 'r') as f:
                    return json.load(f)
            return None

        if response.status_code != 200:
            print(f"  Error fetching {url}: {response.status_code}")
            FETCH_ERRORS[group_id] = f"HTTP {response.status_code} from {url}"
            if os.path.exists(cache_file):
                with open(cache_file, 'r') as f:
                    return json.load(f)
            return None

        cal = icalendar.Calendar.from_ical(response.content)
        events = events_from_calendar(cal, group_id, group)
        FETCH_ERRORS.pop(group_id, None)

        with open(cache_file, 'w') as f:
            json.dump(events, f)

        meta_data = {
            'last_fetch': datetime.now(timezone.utc).isoformat(),
            'etag': response.headers.get('ETag'),
            'last_modified': response.headers.get('Last-Modified'),
        }
        with open(cache_meta_file, 'w') as f:
            json.dump(meta_data, f)

        return events

    except Exception as e:
        print(f"  Error processing {group_id}: {e}")
        FETCH_ERRORS[group_id] = f"{type(e).__name__}: {e}"[:500]
        if os.path.exists(cache_file):
            with open(cache_file, 'r') as f:
                return json.load(f)
        return None


