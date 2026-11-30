"""Tests for the new-event social queue worker.

Run: python -m pytest test_app.py

event_utils.py and networks.py are only copied alongside app.py at build
time (build_lambdas.sh) — for local testing, pull them straight from their
source directories instead of requiring a build first. event_utils.py comes
from packages/calgen, not lambda_src/api: the api Lambdas' own event_utils.py
is a stripped-down stub with only calculate_event_hash, not slugify/
event_slug/has_specific_time.
"""
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

os.environ.setdefault("DYNAMODB_TABLE_NAME", "test-table")
os.environ.setdefault("MASTODON_SECRET_NAME", "test/mastodon")
os.environ.setdefault("BLUESKY_SECRET_NAME", "test/bluesky")
os.environ.setdefault("SITE_BASE_URL", "https://dctech.events")

# Appended, not inserted at 0: this directory's own app.py (already first on
# sys.path via pytest's rootdir insertion) must still win an `import app`.
sys.path.append(os.path.join(os.path.dirname(__file__),
                              "..", "..", "..", "packages", "calgen", "src", "calgen"))
sys.path.append(os.path.join(os.path.dirname(__file__), "..", "social_publisher"))

import app  # noqa: E402

_real_held_until = app._held_until


def _event(**overrides):
    item = {
        "guid": "a1b2c3d4e5f6",
        "title": "DC Python Monthly Meetup",
        "date": "2026-10-01",
        "time": "18:30",
    }
    item.update(overrides)
    return item


# ── composing ────────────────────────────────────────────────────────


def test_format_when_includes_a_specific_time():
    assert app._format_when(_event()) == "Thursday, October 1, 2026 at 6:30 PM"


def test_format_when_omits_the_all_day_sentinel():
    assert app._format_when(_event(time="00:00")) == "Thursday, October 1, 2026"


def test_format_when_omits_a_missing_time():
    event = _event()
    del event["time"]
    assert app._format_when(event) == "Thursday, October 1, 2026"


def test_compose_includes_title_when_and_group():
    url = "https://dctech.events/events/2026-10-01-dc-python-monthly-meetup-a1b2c3d4/"
    text = app.compose_event_post(_event(group="DC Python"), url, 500)
    assert text == (
        "DC Python Monthly Meetup\n\n"
        "Thursday, October 1, 2026 at 6:30 PM\n"
        "Hosted by DC Python\n\n" + url
    )


def test_compose_omits_group_when_absent():
    # Manual/submitted events carry no group field at all.
    url = "https://dctech.events/events/2026-10-01-dc-python-monthly-meetup-a1b2c3d4/"
    text = app.compose_event_post(_event(), url, 500)
    assert "Hosted by" not in text
    assert text.endswith(url)


def test_compose_drops_detail_before_the_link():
    url = "https://dctech.events/events/2026-10-01-dc-python-monthly-meetup-a1b2c3d4/"
    text = app.compose_event_post(
        _event(title="T" * 240, group="G" * 200), url, app.networks.BLUESKY_CHAR_LIMIT
    )
    assert len(text) <= app.networks.BLUESKY_CHAR_LIMIT
    assert text.endswith(url)


def test_compose_never_truncates_the_url():
    url = "https://dctech.events/events/2026-10-01-dc-python-monthly-meetup-a1b2c3d4/"
    text = app.compose_event_post(_event(title="word " * 200), url, 100)
    assert len(text) <= 100
    assert text.endswith(url)


# ── past-event check ─────────────────────────────────────────────────


def test_future_timed_event_is_not_past():
    now = datetime(2026, 10, 1, 12, 0, tzinfo=ZoneInfo("America/New_York"))
    assert app._is_past(_event(date="2026-10-01", time="18:30"), now=now) is False


def test_a_timed_event_earlier_today_is_past():
    now = datetime(2026, 10, 1, 20, 0, tzinfo=ZoneInfo("America/New_York"))
    assert app._is_past(_event(date="2026-10-01", time="18:30"), now=now) is True


def test_an_all_day_event_today_is_not_past():
    now = datetime(2026, 10, 1, 20, 0, tzinfo=ZoneInfo("America/New_York"))
    assert app._is_past(_event(date="2026-10-01", time="00:00"), now=now) is False


def test_an_all_day_event_yesterday_is_past():
    now = datetime(2026, 10, 1, 1, 0, tzinfo=ZoneInfo("America/New_York"))
    assert app._is_past(_event(date="2026-09-30", time="00:00"), now=now) is True


def test_an_event_with_no_date_is_treated_as_past():
    event = _event()
    del event["date"]
    assert app._is_past(event) is True


# ── the queue drain, against a fake table ───────────────────────────


def _split_top_level(text, sep=","):
    """str.split(sep), but ignoring `sep` inside parentheses."""
    parts, depth, current = [], 0, ""
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == sep and depth == 0:
            parts.append(current)
            current = ""
        else:
            current += ch
    parts.append(current)
    return parts


class _FakeTable:
    def __init__(self, items=None):
        self.items = dict(items or {})

    def _key(self, k):
        return (k["PK"], k["SK"])

    def get_item(self, Key):
        item = self.items.get(self._key(Key))
        return {"Item": item} if item else {}

    def query(self, IndexName, KeyConditionExpression, ScanIndexForward=True, Limit=None):
        # Honour the worker's `GSI1PK = X AND GSI1SK <= now` key condition.
        (_, pk_value), (_, sk_max) = (
            c.get_expression()["values"]
            for c in KeyConditionExpression.get_expression()["values"])
        pending = [i for i in self.items.values()
                   if i.get("GSI1PK") == pk_value and i.get("GSI1SK", "") <= sk_max]
        pending.sort(key=lambda i: i.get("GSI1SK", ""), reverse=not ScanIndexForward)
        return {"Items": pending[:Limit] if Limit else pending}

    def update_item(self, Key, UpdateExpression, ExpressionAttributeNames=None,
                     ExpressionAttributeValues=None, ReturnValues=None):
        item = self.items.setdefault(self._key(Key), dict(Key))
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}

        if "REMOVE" in UpdateExpression:
            set_part, remove_part = UpdateExpression.split("REMOVE", 1)
            for attr in remove_part.split(","):
                attr = attr.strip()
                item.pop(names.get(attr, attr), None)
        else:
            set_part = UpdateExpression

        set_part = set_part.replace("SET", "", 1).strip()
        if set_part:
            for assignment in _split_top_level(set_part):
                assignment = assignment.strip()
                if not assignment:
                    continue
                if "if_not_exists" in assignment:
                    left = assignment.split("=")[0].strip()
                    field = names.get(left, left)
                    current = item.get(field, values[":zero"])
                    item[field] = current + values[":one"]
                else:
                    left, right = assignment.split("=")
                    field = names.get(left.strip(), left.strip())
                    item[field] = values[right.strip()]

        return {"Attributes": item}


def _queued(guid, **overrides):
    item = {
        "PK": f"SOCIALQUEUE#{guid}", "SK": "META",
        "GSI1PK": "SOCIALQUEUE#PENDING", "GSI1SK": "2026-09-01T00:00:00Z",
        "event_guid": guid, "status": "pending", "attempts": 0,
    }
    item.update(overrides)
    return item


def test_process_one_returns_empty_when_the_queue_is_empty():
    table = _FakeTable()
    assert app._process_one(table) == {"status": "empty"}


def test_process_one_skips_a_deleted_event():
    table = _FakeTable({("SOCIALQUEUE#abc", "META"): _queued("abc")})
    result = app._process_one(table)
    assert result["status"] == "skipped"
    assert result["reason"] == "event no longer exists"
    assert "GSI1PK" not in table.items[("SOCIALQUEUE#abc", "META")]


def test_process_one_skips_a_past_event(monkeypatch):
    monkeypatch.setattr(app, "_is_past", lambda event, now=None: True)
    table = _FakeTable({
        ("SOCIALQUEUE#abc", "META"): _queued("abc"),
        ("EVENT#abc", "META"): {"PK": "EVENT#abc", "SK": "META", **_event()},
    })
    result = app._process_one(table)
    assert result["status"] == "skipped"
    assert result["reason"] == "event date has passed"
    assert table.items[("SOCIALQUEUE#abc", "META")]["status"] == "skipped"


def test_process_one_posts_to_both_networks(monkeypatch):
    monkeypatch.setattr(app, "_is_past", lambda event, now=None: False)
    monkeypatch.setattr(app.networks, "mastodon_post",
                         lambda secret, text, idempotency_key=None:
                         {"id": "1", "url": "https://dmv.community/@techevents/1"})
    monkeypatch.setattr(app.networks, "bluesky_post",
                         lambda secret, text, **kw:
                         {"uri": "at://did/app.bsky.feed.post/1",
                          "cid": "c", "url": "https://bsky.app/x"})
    monkeypatch.setattr(app, "_secret", lambda name: {})

    table = _FakeTable({
        ("SOCIALQUEUE#abc", "META"): _queued("abc"),
        ("EVENT#abc", "META"): {"PK": "EVENT#abc", "SK": "META", **_event()},
    })
    result = app._process_one(table)
    assert result["status"] == "posted"
    item = table.items[("SOCIALQUEUE#abc", "META")]
    assert item["status"] == "posted"
    assert item["mastodon_id"] == "1"
    assert item["bluesky_uri"] == "at://did/app.bsky.feed.post/1"
    assert "GSI1PK" not in item


def test_process_one_retries_only_the_network_that_failed(monkeypatch):
    monkeypatch.setattr(app, "_is_past", lambda event, now=None: False)
    monkeypatch.setattr(app.networks, "bluesky_post",
                         lambda secret, text, **kw:
                         {"uri": "at://did/app.bsky.feed.post/1",
                          "cid": "c", "url": "https://bsky.app/x"})
    monkeypatch.setattr(app, "_secret", lambda name: {})

    table = _FakeTable({
        # Mastodon already succeeded on a previous hourly attempt.
        ("SOCIALQUEUE#abc", "META"): _queued("abc", mastodon_id="1",
                                              mastodon_url="https://dmv.community/@techevents/1"),
        ("EVENT#abc", "META"): {"PK": "EVENT#abc", "SK": "META", **_event()},
    })
    result = app._process_one(table)
    assert result["status"] == "posted"


def test_process_one_gives_up_after_max_attempts(monkeypatch):
    monkeypatch.setattr(app, "_is_past", lambda event, now=None: False)

    def _boom(*args, **kwargs):
        raise RuntimeError("network is down")

    monkeypatch.setattr(app.networks, "mastodon_post", _boom)
    monkeypatch.setattr(app.networks, "bluesky_post", _boom)
    monkeypatch.setattr(app, "_secret", lambda name: {})

    table = _FakeTable({
        ("SOCIALQUEUE#abc", "META"): _queued(
            "abc", mastodon_attempts=app.MAX_ATTEMPTS - 1,
            bluesky_attempts=app.MAX_ATTEMPTS - 1),
        ("EVENT#abc", "META"): {"PK": "EVENT#abc", "SK": "META", **_event()},
    })
    result = app._process_one(table)
    assert result["status"] == "failed"
    item = table.items[("SOCIALQUEUE#abc", "META")]
    assert item["status"] == "failed"
    assert "GSI1PK" not in item


# ── networks drain independently ─────────────────────────────────────


def _mastodon_down(monkeypatch):
    _stub_posting(monkeypatch)

    def _blocked(*args, **kwargs):
        raise RuntimeError("403: error code: 1010")

    monkeypatch.setattr(app.networks, "mastodon_post", _blocked)


def test_a_failing_network_does_not_hold_back_the_other(monkeypatch):
    _mastodon_down(monkeypatch)
    table = _FakeTable(_seed(
        ("e1", "HacDC", "2026-10-01", "2026-09-01T00:00:00Z"),
        ("e2", "Refresh DC", "2026-10-02", "2026-09-02T00:00:00Z"),
    ))
    first = app._process_one(table)["networks"]
    assert first["bluesky"] == {"status": "posted", "pk": "SOCIALQUEUE#e1",
                                "url": first["bluesky"]["url"]}
    assert first["mastodon"]["status"] == "retry"

    second = app._process_one(table)["networks"]
    # Bluesky moves on to the next event; Mastodon keeps retrying the first.
    assert second["bluesky"]["pk"] == "SOCIALQUEUE#e2"
    assert second["mastodon"]["pk"] == "SOCIALQUEUE#e1"
    assert second["mastodon"]["attempts"] == 2
    assert table.items[("SOCIALQUEUE#e1", "META")]["GSI1PK"] == "SOCIALQUEUE#PENDING"


def test_giving_up_on_one_network_resolves_as_partial(monkeypatch):
    _mastodon_down(monkeypatch)
    table = _FakeTable(_seed(("e1", "HacDC", "2026-10-01", "2026-09-01T00:00:00Z")))
    table.items[("SOCIALQUEUE#e1", "META")].update(
        bluesky_uri="at://x", mastodon_attempts=app.MAX_ATTEMPTS - 1)

    result = app._process_one(table)
    assert result["networks"] == {"mastodon": {
        "status": "failed", "pk": "SOCIALQUEUE#e1",
        "error": "403: error code: 1010", "attempts": app.MAX_ATTEMPTS}}
    item = table.items[("SOCIALQUEUE#e1", "META")]
    assert item["status"] == "partial"
    assert item["mastodon_failed"] is True
    assert "GSI1PK" not in item


def test_a_recovered_network_catches_up_on_what_it_missed(monkeypatch):
    _stub_posting(monkeypatch)
    table = _FakeTable(_seed(
        ("e1", "HacDC", "2026-10-01", "2026-09-01T00:00:00Z"),
        ("e2", "Refresh DC", "2026-10-02", "2026-09-02T00:00:00Z"),
    ))
    # Bluesky already posted e1 during the outage; Mastodon has not.
    table.items[("SOCIALQUEUE#e1", "META")].update(bluesky_uri="at://x",
                                                   mastodon_attempts=3)
    result = app._process_one(table)["networks"]
    assert result["mastodon"]["pk"] == "SOCIALQUEUE#e1"
    assert result["bluesky"]["pk"] == "SOCIALQUEUE#e2"
    assert table.items[("SOCIALQUEUE#e1", "META")]["status"] == "posted"
    assert table.items[("SOCIALQUEUE#e2", "META")]["GSI1PK"] == "SOCIALQUEUE#PENDING"


# ── fair ordering across groups ──────────────────────────────────────


def _seed(*specs):
    """specs: (guid, group, date, enqueued_at)."""
    items = {}
    for guid, group, date, enq in specs:
        items[(f"SOCIALQUEUE#{guid}", "META")] = _queued(guid, GSI1SK=enq)
        items[(f"EVENT#{guid}", "META")] = {
            "PK": f"EVENT#{guid}", "SK": "META",
            **_event(group=group, date=date, guid=guid)}
    return items


def _posted_pk(result):
    """The one item a healthy run posts — both networks must agree on it."""
    pks = {r["pk"] for r in result["networks"].values()}
    assert len(pks) == 1, result
    return pks.pop()


def _stub_posting(monkeypatch):
    monkeypatch.setattr(app, "_is_past", lambda event, now=None: False)
    monkeypatch.setattr(app, "_held_until", lambda event, now=None: None)
    monkeypatch.setattr(app.networks, "mastodon_post",
                         lambda secret, text, idempotency_key=None:
                         {"id": "1", "url": "https://m/1"})
    monkeypatch.setattr(app.networks, "bluesky_post",
                         lambda secret, text, **kw:
                         {"uri": "at://x", "cid": "c", "url": "https://b/1"})
    monkeypatch.setattr(app, "_secret", lambda name: {})


def test_a_burst_from_one_group_does_not_starve_the_others(monkeypatch):
    _stub_posting(monkeypatch)
    table = _FakeTable(_seed(
        ("a1", "AFCEA", "2026-10-01", "2026-09-01T00:00:00Z"),
        ("a2", "AFCEA", "2026-10-02", "2026-09-01T00:00:00Z"),
        ("a3", "AFCEA", "2026-10-03", "2026-09-01T00:00:00Z"),
        ("b1", "HacDC", "2026-11-01", "2026-09-02T00:00:00Z"),
        ("c1", "Refresh DC", "2026-11-02", "2026-09-02T00:00:00Z"),
    ))
    order = [_posted_pk(app._process_one(table)) for _ in range(5)]
    # AFCEA leads (soonest), but never twice in a row while others wait.
    assert order[0] == "SOCIALQUEUE#a1"
    assert set(order[1:3]) == {"SOCIALQUEUE#b1", "SOCIALQUEUE#c1"}
    assert order[3:] == ["SOCIALQUEUE#a2", "SOCIALQUEUE#a3"]


def test_the_soonest_event_goes_first_within_eligible_groups(monkeypatch):
    _stub_posting(monkeypatch)
    table = _FakeTable(_seed(
        ("late", "HacDC", "2027-01-01", "2026-09-01T00:00:00Z"),
        ("soon", "Refresh DC", "2026-10-01", "2026-09-02T00:00:00Z"),
    ))
    assert _posted_pk(app._process_one(table)) == "SOCIALQUEUE#soon"


def test_falls_back_to_soonest_when_every_group_is_recent(monkeypatch):
    _stub_posting(monkeypatch)
    table = _FakeTable(_seed(
        ("a2", "AFCEA", "2026-10-02", "2026-09-01T00:00:00Z"),
        ("a1", "AFCEA", "2026-10-01", "2026-09-01T00:00:00Z"),
    ))
    table.items[(app.STATE_PK, "META")] = {
        "PK": app.STATE_PK, "SK": "META", "recent_groups": ["AFCEA"]}
    assert _posted_pk(app._process_one(table)) == "SOCIALQUEUE#a1"


def test_groupless_events_are_never_held_back(monkeypatch):
    _stub_posting(monkeypatch)
    table = _FakeTable(_seed(
        ("m1", None, "2026-10-01", "2026-09-01T00:00:00Z"),
        ("m2", None, "2026-10-02", "2026-09-01T00:00:00Z"),
    ))
    assert _posted_pk(app._process_one(table)) == "SOCIALQUEUE#m1"
    assert _posted_pk(app._process_one(table)) == "SOCIALQUEUE#m2"
    assert (app.STATE_PK, "META") not in table.items


def test_recent_groups_window_is_bounded(monkeypatch):
    _stub_posting(monkeypatch)
    table = _FakeTable()
    for g in ["A", "B", "C", "D", "B"]:
        app._remember_group(table, g)
    state = table.items[(app.STATE_PK, "META")]
    assert state["recent_groups"] == ["C", "D", "B"]


def test_stale_candidates_are_resolved_while_looking_for_one_to_post(monkeypatch):
    _stub_posting(monkeypatch)
    monkeypatch.setattr(app, "_is_past",
                         lambda event, now=None: event["guid"] == "old")
    table = _FakeTable(_seed(
        ("old", "AFCEA", "2026-01-01", "2026-09-01T00:00:00Z"),
        ("new", "HacDC", "2026-10-01", "2026-09-02T00:00:00Z"),
    ))
    assert _posted_pk(app._process_one(table)) == "SOCIALQUEUE#new"
    assert table.items[("SOCIALQUEUE#old", "META")]["status"] == "skipped"


def test_a_virtual_event_is_skipped_not_posted(monkeypatch):
    _stub_posting(monkeypatch)
    table = _FakeTable(_seed(("v1", "AFCEA", "2026-10-01", "2026-09-01T00:00:00Z"),
                              ("p1", "HacDC", "2026-10-02", "2026-09-02T00:00:00Z")))
    table.items[("EVENT#v1", "META")]["location_type"] = "virtual"
    assert _posted_pk(app._process_one(table)) == "SOCIALQUEUE#p1"
    assert table.items[("SOCIALQUEUE#v1", "META")]["status"] == "skipped"


# ── holding far-off events ───────────────────────────────────────────


def _at(*args):
    return datetime(*args, tzinfo=ZoneInfo("America/New_York"))


def test_an_event_31_days_out_is_held_until_it_is_30_days_out():
    now = _at(2026, 9, 30, 12, 0)
    # 2026-10-31 minus 30 days = midnight Eastern on 2026-10-01 (04:00Z).
    assert app._held_until(_event(date="2026-10-31"), now=now) == "2026-10-01T04:00:00Z"


def test_an_event_within_30_days_is_not_held():
    now = _at(2026, 10, 1, 0, 0, 1)
    assert app._held_until(_event(date="2026-10-31"), now=now) is None
    assert app._held_until(_event(date="2026-10-02"), now=now) is None


def test_a_far_off_event_is_parked_not_posted_or_resolved(monkeypatch):
    _stub_posting(monkeypatch)
    monkeypatch.setattr(app, "_held_until", _real_held_until)
    monkeypatch.setattr(app, "_now", lambda: _at(2026, 9, 15, 12, 0))
    table = _FakeTable(_seed(
        ("far", "AFCEA", "2026-12-01", "2026-09-01T00:00:00Z"),
        ("near", "HacDC", "2026-10-01", "2026-09-02T00:00:00Z"),
    ))
    assert _posted_pk(app._process_one(table)) == "SOCIALQUEUE#near"
    far = table.items[("SOCIALQUEUE#far", "META")]
    assert far["status"] == "pending"
    assert far["GSI1PK"] == "SOCIALQUEUE#PENDING"
    assert far["GSI1SK"] == "2026-11-01T04:00:00Z"
    assert "mastodon_id" not in far

    # Nothing else is due until the release time...
    assert app._process_one(table) == {"status": "empty"}

    # ...and then it is picked up and posted.
    monkeypatch.setattr(app, "_now", lambda: _at(2026, 11, 1, 9, 0))
    assert _posted_pk(app._process_one(table)) == "SOCIALQUEUE#far"


def test_a_run_with_only_far_off_events_reports_held(monkeypatch):
    _stub_posting(monkeypatch)
    monkeypatch.setattr(app, "_held_until", _real_held_until)
    monkeypatch.setattr(app, "_now", lambda: _at(2026, 9, 15, 12, 0))
    table = _FakeTable(_seed(("far", "AFCEA", "2026-12-01", "2026-09-01T00:00:00Z")))
    result = app._process_one(table)
    assert result == {"status": "held", "pk": "SOCIALQUEUE#far",
                      "until": "2026-11-01T04:00:00Z"}


def test_a_postponed_event_is_held_again_when_it_comes_due(monkeypatch):
    _stub_posting(monkeypatch)
    monkeypatch.setattr(app, "_held_until", _real_held_until)
    monkeypatch.setattr(app, "_now", lambda: _at(2026, 9, 15, 12, 0))
    table = _FakeTable(_seed(("far", "AFCEA", "2026-12-01", "2026-09-01T00:00:00Z")))
    app._process_one(table)
    table.items[("EVENT#far", "META")]["date"] = "2027-01-15"

    monkeypatch.setattr(app, "_now", lambda: _at(2026, 11, 1, 9, 0))
    assert app._process_one(table)["status"] == "held"
    assert table.items[("SOCIALQUEUE#far", "META")]["GSI1SK"] == "2026-12-16T05:00:00Z"


def test_posted_link_uses_the_guid_from_the_key_not_a_recomputed_hash(monkeypatch):
    # Submitted events have short random guids that live only in PK. The
    # slug used to fall back to hashing date/time/title/url, so the link
    # pointed at a page the site never built.
    monkeypatch.setattr(app, "_is_past", lambda event, now=None: False)
    monkeypatch.setattr(app, "_secret", lambda name: {})
    posted = []
    monkeypatch.setattr(app.networks, "mastodon_post",
                         lambda secret, text, idempotency_key=None:
                         posted.append(text) or {"id": "1", "url": "u"})
    monkeypatch.setattr(app.networks, "bluesky_post",
                         lambda secret, text, **kw:
                         posted.append(text) or {"uri": "at://x", "cid": "c", "url": "u"})
    event = _event()
    del event["guid"]
    table = _FakeTable({
        ("SOCIALQUEUE#faa09634", "META"): _queued("faa09634"),
        ("EVENT#faa09634", "META"): {"PK": "EVENT#faa09634", "SK": "META", **event},
    })
    app._process_one(table)
    assert posted
    for text in posted:
        assert text.endswith("/events/2026-10-01-dc-python-monthly-meetup-faa09634/")
