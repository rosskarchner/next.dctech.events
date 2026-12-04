"""Tests for the in-repo scrapers and the aggregator's scraper path (next_dctech_events-vij.1).

Run from packages/calgen's environment (the aggregator imports calgen):
  uv run --frozen --project packages/calgen --with boto3 --with pytest \
      --with lxml --with python-dateutil \
      python -m pytest cdk_next/lambda_src/ical_aggregator/test_scrapers.py
"""
import json
import os
import sys
from datetime import date, datetime, timedelta

import pytest

os.environ.setdefault("DYNAMODB_TABLE_NAME", "test-table")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))
sys.path.insert(0, os.path.dirname(__file__))

import handler  # noqa: E402
import scrapers  # noqa: E402
from scrapers.base import BaseScraper, Event, ScraperError, to_calendar  # noqa: E402

# Inside calgen's 180-day window, which drops anything further out.
SOON = date.today() + timedelta(days=30)
D = SOON.isoformat()              # 2099-04-14 style
LONG = SOON.strftime("%B %d, %Y")  # April 14, 2099 style
SHORT = SOON.strftime("%b %d, %Y")

AIGA_RSS = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item>
  <title>Portfolio Night</title>
  <link>https://dc.aiga.org/events/portfolio-night/</link>
  <description><![CDATA[<div class="item-date">Tuesday, {LONG}</div><p>Bring your work.</p>]]></description>
</item>
</channel></rss>"""

AIGA_DETAIL = f"""<html><body>
<span class="addtocalendar">
  <var class="atc_date_start">{D} 18:30:00</var>
  <var class="atc_date_end">{D} 20:30:00</var>
  <var class="atc_location">Union Market, Washington, DC</var>
</span></body></html>"""

DS_LISTING = f"""<html><body>
<section class="events-page__feed">
  <article class="event-card">
    <h3 class="event-card__title"><a href="https://events.example/cyber">CyberTalks 2099</a></h3>
    <div class="event-card__date">{SHORT}</div>
    <div class="event-card__location">Washington, DC</div>
  </article>
  <article class="event-card">
    <h3 class="event-card__title"><a href="https://events.example/online">Webinar</a></h3>
    <div class="event-card__date">{SHORT}</div>
    <div class="event-card__location">Virtual</div>
  </article>
</section></body></html>"""

DS_DETAIL = f"""<html><head><script type="application/ld+json">
{{"@type": "Event", "name": "CyberTalks 2099", "startDate": "{D}T08:00:00",
 "endDate": "{D}T17:00:00",
 "location": [{{"@type": "Place", "name": "Walter E. Washington Convention Center",
   "address": {{"streetAddress": "801 Mt Vernon Pl NW", "addressLocality": "Washington",
               "addressRegion": "DC", "postalCode": "20001"}}}}]}}
</script></head><body></body></html>"""


@pytest.fixture
def pages(monkeypatch):
    """Serve canned pages to BaseScraper.fetch; anything else is a 404."""
    served = {}

    def fake_fetch(self, url, headers=None):
        if url not in served:
            raise RuntimeError(f"404 {url}")
        return served[url].encode()

    monkeypatch.setattr(BaseScraper, "fetch", fake_fetch)
    # calgen enriches each event from its page's JSON-LD; keep tests offline.
    monkeypatch.setattr("calgen.calendars.fetch_json_ld_data", lambda url: {})
    return served


def _events(name, group=None):
    cal, _ = scrapers.scrape_calendar(name)
    return handler.events_from_calendar(cal, name, group or {"name": name})


def test_aiga_dc_parses_rss_and_detail_times(pages):
    pages[scrapers.AigaDcScraper.RSS_URL] = AIGA_RSS
    pages["https://dc.aiga.org/events/portfolio-night/"] = AIGA_DETAIL

    (ev,) = _events("aiga-dc")
    assert ev["title"] == "Portfolio Night"
    assert (ev["date"], ev["time"]) == (D, "18:30")
    assert ev["end_time"] == "20:30"
    assert ev["location"].startswith("Union Market")
    assert ev["url"] == "https://dc.aiga.org/events/portfolio-night/"


def test_defensescoop_uses_ldjson_and_skips_virtual(pages):
    pages[scrapers.DefenseScoopScraper.url] = DS_LISTING
    pages["https://events.example/cyber"] = DS_DETAIL

    (ev,) = _events("defensescoop")
    assert ev["title"] == "CyberTalks 2099"
    assert (ev["date"], ev["time"]) == (D, "08:00")
    assert "Convention Center" in ev["location"]


def test_unreadable_source_raises(pages):
    with pytest.raises(ScraperError):
        scrapers.scrape_calendar("defensescoop")


def test_unknown_scraper_name_raises():
    with pytest.raises(ScraperError, match="unknown scraper"):
        scrapers.get_scraper("../../etc/passwd")


def test_dmv_filter_drops_out_of_area_events(monkeypatch):
    class Fake(BaseScraper):
        name = "Fake"

        def scrape(self):
            return [Event("Here", datetime(2099, 1, 1, 18), location="Arlington, VA"),
                    Event("There", datetime(2099, 1, 1, 18), location="San Diego, CA"),
                    Event("Nowhere", datetime(2099, 1, 1, 18))]

    monkeypatch.setitem(scrapers.REGISTRY, "fake", Fake)
    cal, n = scrapers.scrape_calendar("fake")
    assert n == 1
    assert [str(v["summary"]) for v in cal.walk("VEVENT")] == ["Here"]


def test_naive_times_are_dc_local():
    cal = to_calendar([Event("T", datetime(2099, 7, 1, 18, 0))], "X")
    (ve,) = cal.walk("VEVENT")
    assert ve["dtstart"].dt.utcoffset().total_seconds() == -4 * 3600  # EDT


# ── aggregator handling ─────────────────────────────────────────────

GROUP = {"id": "defensescoop", "name": "DefenseScoop", "scraper": "defensescoop"}
UPCOMING = {"title": "Old", "date": "2099-01-01", "time": "", "url": "https://x"}


@pytest.fixture
def cache_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(handler, "ICAL_CACHE_DIR", str(tmp_path))
    return tmp_path


def test_zero_events_with_upcoming_cached_is_an_error(pages, cache_dir):
    pages[scrapers.DefenseScoopScraper.url] = "<html><body>redesigned</body></html>"
    (cache_dir / "defensescoop.json").write_text(json.dumps([UPCOMING]))

    with pytest.raises(ScraperError, match="keeping them"):
        handler.fetch_scraper_events(GROUP)
    # the cache is left alone
    assert json.loads((cache_dir / "defensescoop.json").read_text()) == [UPCOMING]


def test_zero_events_with_nothing_upcoming_is_fine(pages, cache_dir):
    pages[scrapers.DefenseScoopScraper.url] = "<html><body></body></html>"
    past = {**UPCOMING, "date": "2000-01-01"}
    (cache_dir / "defensescoop.json").write_text(json.dumps([past]))

    assert handler.fetch_scraper_events(GROUP) == []


def test_failed_scrape_leaves_group_unprocessed(monkeypatch, cache_dir):
    """A failing group must not reach _persist_group or the prune step."""
    monkeypatch.setattr(handler.db, "get_all_groups", lambda: [GROUP])
    monkeypatch.setattr(handler, "_seed_caches", lambda groups: None)
    monkeypatch.setattr(handler, "_persist_jsonld_cache", lambda: None)

    def boom(group):
        raise ScraperError("site down")

    persisted, pruned = [], []
    monkeypatch.setattr(handler, "fetch_scraper_events", boom)
    monkeypatch.setattr(handler, "_persist_group", lambda g, e: persisted.append(g))
    monkeypatch.setattr(handler, "_prune_stale_ical_events",
                        lambda p, f: pruned.append(p) or 0)

    result = handler.lambda_handler({}, None)

    assert persisted == [] and pruned == []
    assert result["groups_processed"] == 0
    assert "site down" in result["errors"][0]


def test_scraper_field_wins_over_ical(monkeypatch):
    calls = []
    monkeypatch.setattr(handler, "fetch_scraper_events", lambda g: calls.append("scraper") or [])
    monkeypatch.setattr(handler, "fetch_ical_and_extract_events",
                        lambda *a: calls.append("ical") or [])

    handler._fetch_group_events({**GROUP, "ical": "https://old.example/feed.ics"})
    handler._fetch_group_events({"id": "g", "ical": "https://old.example/feed.ics"})

    assert calls == ["scraper", "ical"]


# ── twice-daily throttle ────────────────────────────────────────────

def _scrape_counter(monkeypatch):
    calls = []

    def fake(scraper):
        calls.append(scraper.name)
        return to_calendar([], "X"), 0

    monkeypatch.setattr(scrapers, "scrape_calendar", fake)
    return calls


def _write_meta(cache_dir, **meta):
    (cache_dir / "defensescoop.meta").write_text(json.dumps(meta))


def test_recent_scrape_returns_cache_without_scraping(monkeypatch, cache_dir):
    calls = _scrape_counter(monkeypatch)
    (cache_dir / "defensescoop.json").write_text(json.dumps([UPCOMING]))
    recent = (datetime.now(handler.timezone.utc) - timedelta(hours=8)).isoformat()
    _write_meta(cache_dir, scraper="defensescoop", last_scrape=recent)

    assert handler.fetch_scraper_events(GROUP) == [UPCOMING]
    assert calls == []


def test_stale_scrape_runs_and_stamps_meta(monkeypatch, cache_dir):
    calls = _scrape_counter(monkeypatch)
    (cache_dir / "defensescoop.json").write_text(json.dumps([]))
    stale = (datetime.now(handler.timezone.utc) - timedelta(hours=12)).isoformat()
    _write_meta(cache_dir, scraper="defensescoop", last_scrape=stale)

    handler.fetch_scraper_events(GROUP)

    assert calls == ["DefenseScoop"]
    meta = json.loads((cache_dir / "defensescoop.meta").read_text())
    assert meta["scraper"] == "defensescoop" and meta["last_scrape"] > stale


def test_switching_from_ical_scrapes_immediately(monkeypatch, cache_dir):
    """A group's old feed meta (etag, last_fetch) must not count as a scrape."""
    calls = _scrape_counter(monkeypatch)
    (cache_dir / "defensescoop.json").write_text(json.dumps([]))
    _write_meta(cache_dir, last_fetch=datetime.now(handler.timezone.utc).isoformat())

    handler.fetch_scraper_events(GROUP)
    assert calls == ["DefenseScoop"]


@pytest.fixture
def cache_store(monkeypatch, cache_dir):
    writes = []
    monkeypatch.setattr(handler.db, "get_ical_cache",
                        lambda gid: {"events": [], "meta": {"last_scrape": "old"}})
    monkeypatch.setattr(handler.db, "put_ical_cache",
                        lambda gid, events, meta: writes.append(meta))
    return writes


def test_scraper_group_saves_new_meta_even_with_same_events(cache_store, cache_dir):
    _write_meta(cache_dir, scraper="defensescoop", last_scrape="new")
    handler._persist_group(GROUP, [])
    assert cache_store == [{"scraper": "defensescoop", "last_scrape": "new"}]


def test_ical_group_does_not_save_meta_only_changes(cache_store, cache_dir):
    (cache_dir / "plain.meta").write_text(json.dumps({"last_fetch": "new"}))
    handler._persist_group({"id": "plain", "name": "Plain", "ical": "https://x"}, [])
    assert cache_store == []


# ── registry and group sources ──────────────────────────────────────

def test_registry_matches_db_scraper_names():
    """db.SCRAPER_NAMES is what the API/MCP validate against; it must list
    exactly the scrapers this Lambda can run."""
    assert sorted(scrapers.REGISTRY) == sorted(handler.db.SCRAPER_NAMES)


def test_for_group_picks_source():
    assert scrapers.for_group({"id": "g", "ical": "https://x"}) is None
    key, s = scrapers.for_group({"id": "g", "scraper": "afcea"})
    assert key == "afcea" and isinstance(s, scrapers.AfceaScraper)
    key, s = scrapers.for_group({"id": "g", "name": "Refresh DC", "eventbrite_group": "1039770801"})
    assert key == "eventbrite:1039770801"
    assert s.url == "https://www.eventbrite.com/o/1039770801" and s.name == "Refresh DC"
    with pytest.raises(ScraperError, match="not both"):
        scrapers.for_group({"id": "g", "scraper": "afcea", "eventbrite_group": "1039770801"})
    with pytest.raises(ScraperError, match="organizer id"):
        scrapers.for_group({"id": "g", "eventbrite_group": "../../x"})


def test_eventbrite_group_dispatches_to_scraper(monkeypatch):
    calls = []
    monkeypatch.setattr(handler, "fetch_scraper_events", lambda g: calls.append(g["id"]) or [])
    monkeypatch.setattr(handler, "fetch_ical_and_extract_events", lambda *a: calls.append("ical"))
    handler._fetch_group_events({"id": "refresh-dc", "eventbrite_group": "1039770801",
                                 "ical": "https://old.example/feed.ics"})
    assert calls == ["refresh-dc"]


def test_switching_scraper_to_eventbrite_scrapes_immediately(monkeypatch, cache_dir):
    calls = _scrape_counter(monkeypatch)
    (cache_dir / "refresh-dc.json").write_text(json.dumps([]))
    (cache_dir / "refresh-dc.meta").write_text(json.dumps(
        {"scraper": "aiga-dc", "last_scrape": datetime.now(handler.timezone.utc).isoformat()}))
    handler.fetch_scraper_events({"id": "refresh-dc", "name": "Refresh DC",
                                  "eventbrite_group": "1039770801"})
    assert calls == ["Refresh DC"]
    meta = json.loads((cache_dir / "refresh-dc.meta").read_text())
    assert meta["scraper"] == "eventbrite:1039770801"


# ── DMV filter ──────────────────────────────────────────────────────

@pytest.mark.parametrize("location,keep", [
    ("Carahsoft Technology, Reston, VA", True),
    ("Live Casino - 7002 Arundel Mills Cir, Hanover, MD", True),
    ("Hilton The Main, Norfolk, VA", False),
    ("Chesapeake , VA", False),
    ("4525 Main St, Virginia Beach, VA 23462", False),
    ("Richmond, Virginia", False),
    ("Virginia Beach Blvd, Arlington, VA", True),  # street name, not the city
    ("New York, NY", False),
])
def test_dmv_filter(location, keep):
    assert scrapers.base.is_dmv_event(Event("T", datetime(2099, 1, 1), location=location)) is keep


# ── AFCEA ───────────────────────────────────────────────────────────

def _afcea_item(title, href, when, time_text="", location="Reston, VA", chapter=""):
    t = f'<div class="field--name-time">{time_text}</div>' if time_text else ""
    c = f'<div class="field field--name-chapter">{chapter}</div>' if chapter else ""
    return (f'<div class="event-item"><h3 class="title"><a href="{href}">{title}</a></h3>'
            f'{c}<time>{when}</time>{t}<div class="location">{location}</div></div>')


def test_afcea_follows_pages_and_reads_time_ranges(pages):
    base = scrapers.AfceaScraper.url
    pager = '<nav class="pager"><a rel="next" href="?page=1">next</a></nav>'
    pages[base] = ("<html><body>" + _afcea_item("AFCEA DC Winter Gala", "/gala", LONG,
                                              "7:30-10:30pm ET", "National Building Museum, Washington, DC")
                   + pager + "</body></html>")
    pages[base + "?page=1"] = ("<html><body>"
                               + _afcea_item("AFCEA NOVA Luncheon", "/lunch", LONG, "11:00-1:00pm")
                               + _afcea_item("Hampton Roads Luncheon", "/hr", LONG, "11 am - 1 pm",
                                             "Hilton Main, Norfolk, VA")
                               + "</body></html>")

    evs = {e["title"]: e for e in _events("afcea")}

    assert set(evs) == {"AFCEA DC Winter Gala", "AFCEA NOVA Luncheon"}
    gala = evs["AFCEA DC Winter Gala"]
    assert (gala["time"], gala["end_time"]) == ("19:30", "22:30")
    assert gala["url"] == "https://www.afcea.org/gala"
    assert (evs["AFCEA NOVA Luncheon"]["time"], evs["AFCEA NOVA Luncheon"]["end_time"]) == ("11:00", "13:00")


def test_afcea_unreadable_later_page_fails_whole_scrape(pages):
    base = scrapers.AfceaScraper.url
    pages[base] = ("<html><body>" + _afcea_item("AFCEA DC Luncheon", "/l", LONG, "11:30 am - 1 pm")
                   + '<nav class="pager"><a rel="next" href="?page=1">next</a></nav></body></html>')
    with pytest.raises(ScraperError):  # page 1 is a 404
        scrapers.scrape_calendar("afcea")


# ── GovExec events (Washington Technology's calendar) ───────────────

def _govexec_card(title, href, day, time_text, location):
    return (f'<a class="card resource-card" href="{href}"><div>'
            f'<span class="calendar-event-date">{day}</span><br/><span>{time_text}</span>'
            f'<div><span class="calendar-event-name font-weight-bold">{title}</span></div></div>'
            f'<div><span class="calendar-event-location">{location}</span></div></a>')


def test_govexec_parses_cards_infers_year_and_filters(pages):
    day = SOON.strftime("%A, %B ") + str(SOON.day)
    pages[scrapers.GovExecEventsScraper.url] = "<html><body>" + "".join([
        _govexec_card("CIO Summit", "https://events.example/cio/?p=ge-events-featured", day,
                      "8 AM - 5:30 PM EST", "Reston, VA"),
        _govexec_card("CIO Summit", "https://events.example/cio/?p=ge-events-upcoming", day,
                      "8 AM - 5:30 PM EST", "Reston, VA"),
        _govexec_card("AI Webinar", "https://events.example/web/", day, "2 PM - 3 PM EST", "Virtual"),
        _govexec_card("NY Power 100", "https://events.example/ny/", day, "6:30 PM - 8:30 PM EST",
                      "New York, NY"),
    ]) + "</body></html>"

    (ev,) = _events("govexec-events")
    assert ev["title"] == "CIO Summit"
    assert (ev["date"], ev["time"], ev["end_time"]) == (D, "08:00", "17:30")
    assert ev["url"] == "https://events.example/cio/"  # placement tag dropped


def test_govexec_year_follows_weekday():
    from scrapers.govexec import _infer_date
    today = date(2026, 12, 4)
    assert _infer_date("Thursday, December 10", today) == date(2026, 12, 10)
    assert _infer_date("Wednesday, January 20", today) == date(2027, 1, 20)


def test_govexec_page_without_cards_is_an_error(pages):
    pages[scrapers.GovExecEventsScraper.url] = "<html><body>redesigned</body></html>"
    with pytest.raises(ScraperError, match="no event cards"):
        scrapers.scrape_calendar("govexec-events")


# ── Eventbrite ──────────────────────────────────────────────────────

def _eventbrite_page(events, **props):
    data = {"props": {"pageProps": {"upcomingEvents": events, **props}}}
    return ('<html><script id="__NEXT_DATA__" type="application/json">'
            + json.dumps(data) + "</script></html>")


def _eb(name, location=None, online=False, **kw):
    ev = {"name": name, "start_date": D, "start_time": "18:30:00", "end_date": D,
          "end_time": "20:30:00", "timezone": "America/New_York",
          "url": f"https://www.eventbrite.com/e/{name.lower().replace(' ', '-')}",
          "is_online_event": online, **kw}
    if location:
        ev["primary_venue"] = {"name": location[0], "address": {"localized_address_display": location[1]}}
    return ev


def test_eventbrite_parses_and_keeps_local_and_online(pages):
    pages["https://www.eventbrite.com/o/1039770801"] = _eventbrite_page([
        _eb("Design Night", ("WeWork", "1440 G St NW, Washington, DC 20005")),
        _eb("Remote Talk", online=True),
        _eb("Austin Mixer", ("Venue", "Austin, TX")),
        _eb("Gone", ("WeWork", "Washington, DC"), is_cancelled=True),
    ])
    group = {"id": "refresh-dc", "name": "Refresh DC", "eventbrite_group": "1039770801"}
    _, scraper = scrapers.for_group(group)
    cal, _ = scrapers.scrape_calendar(scraper)
    evs = {e["title"]: e for e in handler.events_from_calendar(cal, "refresh-dc", group)}

    assert set(evs) == {"Design Night", "Remote Talk"}
    assert (evs["Design Night"]["time"], evs["Design Night"]["end_time"]) == ("18:30", "20:30")
    assert evs["Design Night"]["location"].startswith("WeWork")
    assert evs["Remote Talk"]["location_type"] == "virtual"


def test_eventbrite_other_timezone_is_converted(pages):
    pages["https://www.eventbrite.com/o/12345"] = _eventbrite_page(
        [_eb("West Coast", ("Hall", "Washington, DC"), timezone="America/Los_Angeles")])
    _, scraper = scrapers.for_group({"id": "g", "name": "G", "eventbrite_group": "12345"})
    cal, _ = scrapers.scrape_calendar(scraper)
    (ev,) = handler.events_from_calendar(cal, "g", {"name": "G"})
    assert ev["time"] == "21:30"


@pytest.mark.parametrize("page,match", [
    ("<html>no data</html>", "__NEXT_DATA__"),
    (_eventbrite_page([], upcomingEventsFailed=True), "failed to load"),
])
def test_eventbrite_unusable_page_is_an_error(pages, page, match):
    pages["https://www.eventbrite.com/o/12345"] = page
    _, scraper = scrapers.for_group({"id": "g", "name": "G", "eventbrite_group": "12345"})
    with pytest.raises(ScraperError, match=match):
        scrapers.scrape_calendar(scraper)


# ── source health (next_dctech_events-vij.6) ────────────────────────

@pytest.fixture
def health(monkeypatch):
    store = {"groups": {}, "puts": 0}
    monkeypatch.setattr(handler.db, "get_source_health", lambda: json.loads(json.dumps(store["groups"])))

    def put(groups):
        store["groups"] = groups
        store["puts"] += 1
    monkeypatch.setattr(handler.db, "put_source_health", put)
    return store


def test_health_counts_failures_and_clears_on_success(health):
    handler._record_source_health(set(), {"a": "site down"}, {"a", "b"})
    handler._record_source_health(set(), {"a": "still down"}, {"a", "b"})
    h = health["groups"]["a"]
    assert h["failures"] == 2 and h["last_error"] == "still down"
    assert h["first_failure"] <= h["last_failure"]

    handler._record_source_health({"a"}, {}, {"a", "b"})
    assert health["groups"] == {}


def test_health_is_not_rewritten_when_nothing_changed(health):
    handler._record_source_health({"a", "b"}, {}, {"a", "b"})
    assert health["puts"] == 0


def test_health_keeps_groups_outside_a_partial_run_and_drops_removed_ones(health):
    health["groups"] = {"a": {"failures": 3, "first_failure": "x", "last_failure": "x", "last_error": "e"},
                        "gone": {"failures": 1, "first_failure": "x", "last_failure": "x", "last_error": "e"}}
    handler._record_source_health({"b"}, {}, {"a", "b"})
    assert set(health["groups"]) == {"a"}


def test_handler_records_failed_groups(monkeypatch, cache_dir, health):
    monkeypatch.setattr(handler.db, "get_all_groups", lambda: [GROUP])
    monkeypatch.setattr(handler, "_seed_caches", lambda groups: None)
    monkeypatch.setattr(handler, "_persist_jsonld_cache", lambda: None)

    def boom(group):
        raise ScraperError("site down")
    monkeypatch.setattr(handler, "fetch_scraper_events", boom)

    handler.lambda_handler({}, None)
    assert health["groups"]["defensescoop"]["last_error"] == "site down"


# ── iCal feed failures reach source health (next_dctech_events-5bp) ──

def test_failed_ical_feed_is_recorded_but_cache_still_served(monkeypatch, cache_dir, health):
    group = {"id": "plain", "name": "Plain", "ical": "https://feed.example/x.ics"}
    monkeypatch.setattr(handler.db, "get_all_groups", lambda: [group])
    monkeypatch.setattr(handler, "_seed_caches", lambda groups: None)
    monkeypatch.setattr(handler, "_persist_jsonld_cache", lambda: None)
    persisted = []
    monkeypatch.setattr(handler, "_persist_group", lambda g, e: persisted.append(e) or (set(), 0))
    monkeypatch.setattr(handler, "_prune_stale_ical_events", lambda p, f: 0)
    monkeypatch.setattr("calgen.calendars.ICAL_CACHE_DIR", str(cache_dir))
    (cache_dir / "plain.json").write_text(json.dumps([UPCOMING]))

    class Resp:
        status_code = 503
        headers = {}
    monkeypatch.setattr("calgen.calendars.safe_get", lambda *a, **k: Resp())

    handler.lambda_handler({}, None)

    assert persisted == [[UPCOMING]]  # cached events kept, group processed
    assert health["groups"]["plain"]["last_error"] == "HTTP 503 from https://feed.example/x.ics"


def test_recovered_ical_feed_clears_its_failure(monkeypatch, cache_dir, health):
    health["groups"] = {"plain": {"failures": 3, "first_failure": "x", "last_failure": "x", "last_error": "e"}}
    group = {"id": "plain", "name": "Plain", "ical": "https://feed.example/x.ics"}
    monkeypatch.setattr(handler.db, "get_all_groups", lambda: [group])
    monkeypatch.setattr(handler, "_seed_caches", lambda groups: None)
    monkeypatch.setattr(handler, "_persist_jsonld_cache", lambda: None)
    monkeypatch.setattr(handler, "_persist_group", lambda g, e: (set(), 0))
    monkeypatch.setattr(handler, "_prune_stale_ical_events", lambda p, f: 0)

    class Resp:
        status_code = 200
        headers = {}
        content = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nEND:VCALENDAR\r\n"
    monkeypatch.setattr("calgen.calendars.safe_get", lambda *a, **k: Resp())

    handler.lambda_handler({}, None)
    assert health["groups"] == {}


def test_afcea_filters_by_chapter_when_location_is_vague(pages):
    pages[scrapers.AfceaScraper.url] = "<html><body>" + "".join([
        _afcea_item("Small Business Breakfast", "/sbb", LONG, location="VA",
                    chapter="Washington DC Chapter"),
        _afcea_item("Maritime Operations Summit", "/mois", LONG, location="VA",
                    chapter="Hampton Roads Chapter"),
        _afcea_item("National Event", "/nat", LONG, location="Washington, DC"),
    ]) + "</body></html>"
    assert {e["title"] for e in _events("afcea")} == {"Small Business Breakfast", "National Event"}
