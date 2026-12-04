"""Tests for the MCP group tools.

Run: python -m pytest test_group_tools.py
"""
import os
import sys

import pytest

os.environ.setdefault("DYNAMODB_TABLE_NAME", "test-table")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))

import server  # noqa: E402

GROUP = {"id": "station-dc", "name": "STATION DC", "active": True,
         "website": "https://stationdc.com", "ical": "https://luma.com/ics",
         "categories": ["startups"]}


@pytest.fixture
def puts(monkeypatch):
    written = []
    monkeypatch.setattr(server.db, "get_group",
                        lambda slug: dict(GROUP) if slug == "station-dc" else None)
    monkeypatch.setattr(server.db, "put_group",
                        lambda slug, data: written.append((slug, data)))
    return written


def test_set_skip_phrases_keeps_other_fields(puts):
    out = server.set_group_skip_phrases("station-dc", [" Members Only ", ""])

    assert out == {"slug": "station-dc", "skip_phrases": ["Members Only"]}
    ((slug, data),) = puts
    assert slug == "station-dc"
    assert data["skip_phrases"] == ["Members Only"]
    assert data["ical"] == GROUP["ical"] and data["categories"] == ["startups"]
    assert "id" not in data


def test_set_skip_phrases_rejects_non_strings(puts):
    with pytest.raises(ValueError):
        server.set_group_skip_phrases("station-dc", [1])
    assert puts == []


def test_set_skip_phrases_unknown_group(puts):
    with pytest.raises(Exception):
        server.set_group_skip_phrases("nope", ["x"])


@pytest.fixture
def valid_slugs(monkeypatch):
    monkeypatch.setattr(server.db, "valid_category_slugs",
                        lambda: {"startups", "social"})


def test_set_category_rules_cleans_and_keeps_other_fields(puts, valid_slugs):
    out = server.set_group_category_rules(
        "station-dc", [{"phrase": " Mixer ", "categories": ["social"]}])

    assert out["category_rules"] == [{"phrase": "Mixer", "categories": ["social"]}]
    ((_, data),) = puts
    assert data["category_rules"] == out["category_rules"]
    assert data["categories"] == ["startups"]


@pytest.mark.parametrize("rule", [
    {"phrase": "", "categories": ["social"]},
    {"phrase": "x", "categories": []},
    {"phrase": "x", "categories": ["tech-culture"]},
    "x",
])
def test_set_category_rules_rejects_bad_rules(puts, valid_slugs, rule):
    with pytest.raises(ValueError):
        server.set_group_category_rules("station-dc", [rule])
    assert puts == []


def test_set_group_categories_validates(puts, valid_slugs):
    with pytest.raises(ValueError):
        server.set_group_categories("station-dc", ["nope"])
    server.set_group_categories("station-dc", ["social"])
    assert puts[0][1]["categories"] == ["social"]


# ── event sources (next_dctech_events-vij.2) ────────────────────────

def test_set_group_source_switches_and_clears_others(puts):
    out = server.set_group_source("station-dc", eventbrite_group="https://www.eventbrite.com/o/refresh-dc-1039770801")
    assert out == {"slug": "station-dc", "eventbrite_group": "1039770801"}
    ((_, data),) = puts
    assert data["eventbrite_group"] == "1039770801"
    assert "ical" not in data and "scraper" not in data
    assert data["categories"] == ["startups"] and data["name"] == "STATION DC"


def test_set_group_source_scraper(puts):
    server.set_group_source("station-dc", scraper="afcea")
    ((_, data),) = puts
    assert data["scraper"] == "afcea" and "ical" not in data


@pytest.mark.parametrize("kwargs", [
    {},
    {"scraper": "afcea", "ical": "https://x.example/f.ics"},
    {"scraper": "../../etc/passwd"},
    {"eventbrite_group": "not-a-number"},
    {"ical": "javascript:alert(1)"},
])
def test_set_group_source_rejects_bad_input(puts, kwargs):
    with pytest.raises(ValueError):
        server.set_group_source("station-dc", **kwargs)
    assert puts == []


def test_add_group_with_scraper(monkeypatch, valid_slugs):
    written = []
    monkeypatch.setattr(server.db, "get_group", lambda slug: None)
    monkeypatch.setattr(server.db, "put_group", lambda slug, data: written.append((slug, data)))
    out = server.add_group("AFCEA", "https://www.afcea.org", ["startups"], scraper="afcea")
    assert out == {"slug": "afcea", "scraper": "afcea"}
    ((_, data),) = written
    assert data["scraper"] == "afcea" and "ical" not in data


def test_add_group_still_takes_ical_by_keyword(monkeypatch, valid_slugs):
    written = []
    monkeypatch.setattr(server.db, "get_group", lambda slug: None)
    monkeypatch.setattr(server.db, "put_group", lambda slug, data: written.append((slug, data)))
    server.add_group(name="X Group", website="https://x", ical="https://x/f.ics", categories=["startups"])
    assert written[0][1]["ical"] == "https://x/f.ics"


def test_list_groups_shows_source(monkeypatch):
    monkeypatch.setattr(server.db, "get_all_groups", lambda: [
        dict(GROUP), {"id": "afcea", "name": "AFCEA", "scraper": "afcea",
                      "ical": "https://old/feed.ics"},
        {"id": "refresh-dc", "name": "Refresh DC", "eventbrite_group": "1039770801"}])
    rows = {r["slug"]: r for r in server.list_groups()}
    assert rows["station-dc"]["source"] == "ical"
    assert rows["afcea"]["source"] == "scraper"
    assert rows["refresh-dc"]["source"] == "eventbrite_group"
    assert rows["refresh-dc"]["eventbrite_group"] == "1039770801"


def test_group_item_to_dict_keeps_every_field():
    """k04: setters round-trip this dict, so a dropped field gets erased."""
    item = {"PK": "GROUP#g", "SK": "META", "GSI1PK": "ACTIVE#0", "GSI1SK": "NAME#G",
            "name": "G", "active": False, "status_reason": "feed is dead",
            "eventbrite_group": "1039770801", "something_new": "kept"}
    g = server.db._group_item_to_dict(item)
    assert g == {"id": "g", "name": "G", "active": False, "status_reason": "feed is dead",
                 "eventbrite_group": "1039770801", "something_new": "kept"}


def test_status_reason_survives_another_setter(monkeypatch):
    stored = {"PK": "GROUP#g", "SK": "META", "name": "G", "active": False,
              "status_reason": "feed is dead", "ical": "https://x/f.ics"}
    monkeypatch.setattr(server.db, "get_group", lambda slug: server.db._group_item_to_dict(stored))
    written = []
    monkeypatch.setattr(server.db, "put_group", lambda slug, data: written.append(data))
    server.set_group_skip_phrases("g", ["members only"])
    assert written[0]["status_reason"] == "feed is dead"
