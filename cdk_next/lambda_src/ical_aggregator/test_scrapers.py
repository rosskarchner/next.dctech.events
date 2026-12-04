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

    def fake(name):
        calls.append(name)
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

    assert calls == ["defensescoop"]
    meta = json.loads((cache_dir / "defensescoop.meta").read_text())
    assert meta["scraper"] == "defensescoop" and meta["last_scrape"] > stale


def test_switching_from_ical_scrapes_immediately(monkeypatch, cache_dir):
    """A group's old feed meta (etag, last_fetch) must not count as a scrape."""
    calls = _scrape_counter(monkeypatch)
    (cache_dir / "defensescoop.json").write_text(json.dumps([]))
    _write_meta(cache_dir, last_fetch=datetime.now(handler.timezone.utc).isoformat())

    handler.fetch_scraper_events(GROUP)
    assert calls == ["defensescoop"]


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
