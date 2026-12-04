"""Tests for the daily ops email's failing-source section (vij.6)."""
import os
import sys
from datetime import datetime, timezone

import pytest

os.environ.setdefault("DYNAMODB_TABLE_NAME", "test-table")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "api"))
sys.path.insert(0, os.path.dirname(__file__))

import queue_notification as qn  # noqa: E402

NOW = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)


def _h(first):
    return {"failures": 6, "first_failure": first, "last_failure": first, "last_error": "boom"}


def test_failing_sources_needs_a_full_day():
    health = {"old": _h("2026-12-04T11:00:00+00:00"), "new": _h("2026-12-05T08:00:00+00:00"),
              "junk": {"failures": 1}}
    assert [g for g, _ in qn.failing_sources(health, NOW)] == ["old"]


@pytest.fixture
def stub(monkeypatch):
    def setup(drafts, health):
        monkeypatch.setattr(qn.db, "get_drafts_by_status", lambda s: drafts)
        monkeypatch.setattr(qn.db, "get_source_health", lambda: health)
    return setup


def test_mail_for_failing_sources_alone(stub):
    stub([], {"afcea": _h("2020-01-01T00:00:00+00:00")})
    out = qn.lambda_handler({"dry_run": True}, None)
    assert out["subject"] == "1 failing group source on DC Tech Events"
    assert "afcea: failing since 2020-01-01" in out["body"] and "boom" in out["body"]


def test_no_mail_when_nothing_to_say(stub):
    stub([], {"afcea": _h(datetime.now(timezone.utc).isoformat())})
    assert qn.lambda_handler({"dry_run": True}, None)["sent"] is False
    assert "subject" not in qn.lambda_handler({"dry_run": True}, None)


def test_both_sections(stub):
    stub([{"draft_type": "event", "title": "T", "date": "2027-01-01"}],
         {"afcea": _h("2020-01-01T00:00:00+00:00")})
    out = qn.lambda_handler({"dry_run": True}, None)
    assert out["subject"] == "1 pending submission, 1 failing group source on DC Tech Events"
    assert "awaiting review" in out["body"] and "failing for a day" in out["body"]


def test_threshold_override_only_in_dry_run(stub, monkeypatch):
    stub([], {"afcea": _h(datetime.now(timezone.utc).isoformat())})
    out = qn.lambda_handler({"dry_run": True, "failing_for_hours": 0}, None)
    assert out["failing"] == 1 and "afcea" in out["body"]
    sent = []
    monkeypatch.setattr(qn.ses, "send_email", lambda **kw: sent.append(kw))
    assert qn.lambda_handler({"failing_for_hours": 0}, None)["sent"] is False
    assert sent == []
