"""iCal Aggregator Lambda.

Imports calgen.calendars.fetch_ical_and_extract_events directly (no fork)
via a /tmp-scratch adapter: seeds the cache/meta files calgen expects from
DynamoDB at invocation start, lets calgen's function do its normal file I/O
(including its 4-hour fetch throttle and ETag handling), then persists
results back to ICAL#{group_id}/META cache items and EVENT#{guid}
(source='ical') items. Reads the group list from DynamoDB, not _groups/*.yaml.

A group can name an in-repo scraper (`scraper` field, see scrapers/) instead
of an `ical` URL. Its events are built into an in-memory calendar and parsed
by the same calgen code as a fetched feed, then persisted the same way.

Also persists the JSON-LD page-metadata cache (one CACHE#jsonld blob item)
so Meetup pages aren't refetched on every 4-hour run.
"""
import json
import os
import shutil
from datetime import datetime, timedelta, timezone

SITE_DIR = '/tmp/calgen-site'  # nosec - Lambda scratch space

# calgen reads config.yaml at import time relative to CALGEN_SITE_DIR, so the
# scratch site dir must exist before any calgen import.
os.makedirs(SITE_DIR, exist_ok=True)
if not os.path.exists(os.path.join(SITE_DIR, 'config.yaml')):
    with open(os.path.join(SITE_DIR, 'config.yaml'), 'w') as f:
        f.write('site_name: DC Tech Events\n'
                'base_url: https://dctech.events\n'
                'timezone: US/Eastern\n')
os.environ['CALGEN_SITE_DIR'] = SITE_DIR
os.chdir(SITE_DIR)

from calgen import calendars as calgen_calendars  # noqa: E402
from calgen.calendars import (events_from_calendar,  # noqa: E402
                              fetch_ical_and_extract_events, local_tz)
from calgen.event_utils import (calculate_event_hash, event_categories,  # noqa: E402
                                event_last_day, matches_skip_phrases)

import db  # noqa: E402
import scrapers  # noqa: E402

ICAL_CACHE_DIR = os.path.join(SITE_DIR, '_cache', 'ical')
JSON_LD_CACHE_DIR = os.path.join(SITE_DIR, '_cache', 'json-ld')

JSONLD_CACHE_KEY = db.JSONLD_CACHE_KEY


def _seed_caches(groups):
    """Materialize calgen's expected cache files from DynamoDB items."""
    os.makedirs(ICAL_CACHE_DIR, exist_ok=True)
    os.makedirs(JSON_LD_CACHE_DIR, exist_ok=True)

    for group in groups:
        cache = db.get_ical_cache(group['id'])
        if not cache:
            continue
        with open(os.path.join(ICAL_CACHE_DIR, f"{group['id']}.json"), 'w') as f:
            json.dump(cache['events'], f)
        with open(os.path.join(ICAL_CACHE_DIR, f"{group['id']}.meta"), 'w') as f:
            json.dump(cache['meta'], f)

    table = db._get_table()
    item = table.get_item(Key=JSONLD_CACHE_KEY).get('Item')
    if item:
        for url_hash, data in db._to_plain(item.get('entries', {})).items():
            with open(os.path.join(JSON_LD_CACHE_DIR, f'{url_hash}.json'), 'w') as f:
                json.dump(data, f)


def _persist_jsonld_cache():
    entries = {}
    for filename in os.listdir(JSON_LD_CACHE_DIR):
        if filename.endswith('.json'):
            try:
                with open(os.path.join(JSON_LD_CACHE_DIR, filename)) as f:
                    entries[filename[:-5]] = json.load(f)
            except Exception:
                continue
    import time as _time
    table = db._get_table()
    current = table.get_item(Key=JSONLD_CACHE_KEY).get('Item')
    current_entries = db._to_plain(current.get('entries', {})) if current else {}
    # The MCP server's check_event_source may have replaced an entry with a
    # fresh page read while this run was working from the copy seeded at its
    # start. Keep whichever read is newer, or the run would write the stale
    # entry back and it would stick (next_dctech_events-ba5). Entries written
    # before fetched_at existed sort as oldest.
    for url_hash, theirs in current_entries.items():
        ours = entries.get(url_hash)
        if ours is None or (theirs.get('fetched_at') or '') > (ours.get('fetched_at') or ''):
            entries[url_hash] = theirs
    if current and current_entries == entries:
        return  # unchanged — skip the (large) rewrite
    table.put_item(Item={
        **JSONLD_CACHE_KEY,
        'entries': db._from_plain(entries),
        'ttl': int(_time.time()) + 7 * 86400,
    })


def _read_json(path):
    if not os.path.exists(path):
        return None
    with open(path) as f:
        return json.load(f)


# A scraped site is read at most this often. Just under 12 hours, so with the
# 4-hourly schedule a scraper runs on every third pass: about twice a day.
SCRAPER_MIN_INTERVAL = timedelta(hours=11)


def fetch_scraper_events(group):
    """Run the group's named scraper and return calgen event dicts.

    Raises (ScraperError or anything else) rather than returning nothing
    when the source can't be read: lambda_handler then leaves the group out
    of `processed`, so its cached and materialized events stay as they are
    instead of being pruned as if every one had been cancelled. A scrape that
    suddenly finds no events while upcoming ones are cached is treated the
    same way, since a changed page layout looks exactly like that.

    Throttled by `last_scrape` in the group's ICAL# meta: within
    SCRAPER_MIN_INTERVAL of the last scrape, the cached events are returned
    as they are. _persist_group saves that meta even when the events are
    unchanged (scraper groups only); the site-build trigger ignores changes
    confined to `meta`, so this costs no rebuild.
    """
    gid = group['id']
    name, scraper = scrapers.for_group(group)
    cache_file = os.path.join(ICAL_CACHE_DIR, f'{gid}.json')
    meta_file = os.path.join(ICAL_CACHE_DIR, f'{gid}.meta')
    cached = _read_json(cache_file)
    meta = _read_json(meta_file) or {}
    now = datetime.now(timezone.utc)
    last = meta.get('last_scrape')
    if (cached is not None and last and meta.get('scraper') == name
            and now - datetime.fromisoformat(last) < SCRAPER_MIN_INTERVAL):
        print(f'  {gid}: scraped {last}, using cached events')
        return cached

    cal, count = scrapers.scrape_calendar(scraper)
    events = events_from_calendar(cal, gid, group)
    if not events:
        today = _local_today()
        upcoming = [ev for ev in (cached or [])
                    if ev.get('date') and event_last_day(ev) >= today]
        if upcoming:
            raise scrapers.ScraperError(
                f'{name} found {count} events but {len(upcoming)} upcoming are '
                'cached; keeping them (page layout change?)')
    os.makedirs(ICAL_CACHE_DIR, exist_ok=True)
    with open(cache_file, 'w') as f:
        json.dump(events, f)
    with open(meta_file, 'w') as f:
        json.dump({'scraper': name, 'last_scrape': now.isoformat()}, f)
    return events


def _is_scraped(group):
    return bool(group.get('scraper') or group.get('eventbrite_group'))


def _fetch_group_events(group):
    if _is_scraped(group):
        return fetch_scraper_events(group)
    return fetch_ical_and_extract_events(group['ical'], group['id'], group)


def _local_today():
    """Today in the site's timezone. Lambda runs in UTC, so date.today()
    turns over at 8 pm Eastern."""
    return datetime.now(local_tz).date().isoformat()


def _event_key(ev):
    return calculate_event_hash(ev.get('date', ''), ev.get('time', ''),
                                ev.get('title', ''), ev.get('url'))


def _carry_forward_today(fresh, previous, today):
    """Events from the previous fetch that are under way today but missing
    from this one, so they stay listed for the rest of the day.

    Feeds drop an event once it ends (Meetup does), and the site builds iCal
    events from this cache, so without this a morning meetup vanished at the
    first run after it finished. Only today's events are carried: one
    missing from a future date is a real cancellation or reschedule and
    must still drop out (and be pruned). The cost is that an event
    cancelled on the day stays listed until midnight.
    """
    fresh_keys = {_event_key(ev) for ev in fresh}
    return [ev for ev in (previous or [])
            if ev.get('date') and ev['date'] <= today <= event_last_day(ev)
            and _event_key(ev) not in fresh_keys]


def _persist_group(group, events):
    """Write the group's fresh cache + materialized EVENT# items; prune stale ones."""
    gid = group['id']
    meta = {}
    meta_file = os.path.join(ICAL_CACHE_DIR, f'{gid}.meta')
    if os.path.exists(meta_file):
        with open(meta_file) as f:
            meta = json.load(f)

    # Compare before writing: every DynamoDB put emits a stream record even
    # when the item is unchanged, and the site-build trigger listens for
    # ICAL#/EVENT# records — so a quiet feed must produce zero writes or
    # every aggregator run forces a no-op rebuild. Skipping the cache write
    # also skips persisting fresh fetch meta (etag/last_fetch), which only
    # means the next run re-fetches — the run cadence already matches
    # calgen's 4-hour throttle, so nothing is lost.
    # Scraper groups are the exception: their meta carries the last_scrape
    # time that throttles them, so it is saved even when the events are the
    # same. The site-build trigger ignores changes confined to `meta`
    # (NON_SEMANTIC_ATTRS), so that write starts no rebuild.
    writes = 0
    today = _local_today()
    existing_cache = db.get_ical_cache(gid)
    events = list(events) + _carry_forward_today(
        events, (existing_cache or {}).get('events'), today)
    if (existing_cache is None or existing_cache.get('events') != events
            or (_is_scraped(group) and existing_cache.get('meta') != meta)):
        db.put_ical_cache(gid, events, meta)
        writes += 1

    suppress = group.get('suppress_urls') or []
    if isinstance(suppress, bool):
        suppress = []

    fresh_guids = set()
    for ev in events:
        if not ev.get('date') or event_last_day(ev) < today:
            continue
        if ev.get('url', '') in suppress:
            continue
        # Same rule the site build applies; skipping here also lets
        # _prune_stale_ical_events delete rows written before the phrase was added.
        if matches_skip_phrases(ev, group.get('skip_phrases')):
            continue
        guid = calculate_event_hash(ev.get('date', ''), ev.get('time', ''),
                                    ev.get('title', ''), ev.get('url'))
        fresh_guids.add(guid)
        existing = db.get_event_from_config(guid)
        data = dict(ev)
        data['group'] = group.get('name', gid)
        data['group_id'] = gid
        data['group_website'] = group.get('website', '')
        data['categories'] = event_categories(ev, group)
        if existing:
            # Preserve moderation/overlay state on refresh
            # ...and the re-check stamps, which put_event's full replace would
            # otherwise wipe on every feed change, making the event due again.
            for keep in ('overrides', 'hidden', 'duplicate_of', 'review_status',
                         'last_checked', 'last_check_result', 'last_check_note'):
                if existing.get(keep) is not None:
                    data.setdefault(keep, existing[keep])
            if (existing.get('source') == 'ical'
                    and all(existing.get(k) == v for k, v in data.items())):
                continue  # identical item — don't rewrite, don't wake the trigger
        # New iCal events land in pending_qa — the QA agent's work queue (GSI5).
        # Refreshed events keep whatever status they already had, via the
        # setdefault above. This does not gate publication: get_all_events
        # queries GSI4 and never looks at review_status, so the event is live
        # on the site immediately and QC is a cleanup pass over it.
        db.put_event(guid, data, source='ical',
                     review_status=data.get('review_status', 'pending_qa'),
                     created_at=(existing or {}).get('createdAt'))
        writes += 1
    return fresh_guids, writes


def _prune_stale_ical_events(processed_group_ids, fresh_guids):
    """Delete future source='ical' events for processed groups that vanished
    from their feeds (cancelled/rescheduled)."""
    removed = 0
    for ev in db.get_all_events():
        if ev.get('source') != 'ical':
            continue
        if ev.get('group_id') not in processed_group_ids:
            continue
        if ev['guid'] not in fresh_guids:
            db.delete_event(ev['guid'])
            removed += 1
    return removed


def _record_source_health(processed, failed, current_ids):
    """Count consecutive failed runs per group (see db.get_source_health).

    A success clears the group's entry, and entries for groups no longer
    fetched (deactivated, deleted) are dropped. Written only when something
    changed, so a healthy run costs one read.
    """
    try:
        before = db.get_source_health()
        health = {gid: h for gid, h in before.items()
                  if gid in current_ids and gid not in processed}
        now = datetime.now(timezone.utc).isoformat(timespec='seconds')
        for gid, error in failed.items():
            prev = health.get(gid) or {}
            health[gid] = {
                'failures': int(prev.get('failures', 0)) + 1,
                'first_failure': prev.get('first_failure') or now,
                'last_failure': now,
                'last_error': error[:500],
            }
        if health != before:
            db.put_source_health(health)
    except Exception as e:  # bookkeeping must never fail the run
        print(f'source health not recorded: {e}')


def lambda_handler(event, context):
    only_groups = set((event or {}).get('groups', []))

    eligible = [g for g in db.get_all_groups()
                if g.get('active', True) and (_is_scraped(g) or g.get('ical'))]
    groups = eligible
    if only_groups:
        groups = [g for g in groups if g['id'] in only_groups]

    _seed_caches(groups)

    processed = set()
    all_fresh = set()
    total_writes = 0
    errors = []
    failed = {}
    for group in groups:
        if context and context.get_remaining_time_in_millis() < 60_000:
            errors.append('time budget exhausted; remaining groups skipped')
            break
        try:
            events = _fetch_group_events(group)
            if events is None:
                # fetch failed with no cache — nothing to persist
                failed[group['id']] = (calgen_calendars.FETCH_ERRORS.pop(group['id'], None)
                                       or 'fetch failed and nothing is cached')
                continue
            fresh, writes = _persist_group(group, events)
            all_fresh |= fresh
            total_writes += writes
            processed.add(group['id'])
            # calgen serves a failed feed's cached events; still count it
            # as a failure so a feed that stays dead gets noticed.
            feed_error = calgen_calendars.FETCH_ERRORS.pop(group['id'], None)
            if feed_error and not _is_scraped(group):
                failed[group['id']] = feed_error
        except Exception as e:
            errors.append(f"{group['id']}: {e}")
            failed[group['id']] = str(e)

    pruned = 0
    if processed and not only_groups:
        pruned = _prune_stale_ical_events(processed, all_fresh)

    _record_source_health(processed, failed, {g['id'] for g in eligible})
    _persist_jsonld_cache()
    # Keep /tmp tidy across warm invocations (caches re-seed from DynamoDB)
    shutil.rmtree(os.path.join(SITE_DIR, '_cache'), ignore_errors=True)

    result = {
        'groups_processed': len(processed),
        'events_fresh': len(all_fresh),
        'items_written': total_writes,
        'stale_pruned': pruned,
        'errors': errors[:20],
    }
    print(json.dumps(result))
    return result
