"""Topic pages worded for searches like "DC AI events".

Run: python -m pytest test_category_seo.py
"""
import json
import re
from datetime import date, timedelta
from pathlib import Path

import pytest
import yaml

from calgen.app import create_app
from calgen.category_seo import category_copy, item_list, month_breakdown, top_groups
from calgen.event_utils import event_slug

SITE_DIR = Path(__file__).resolve().parents[3] / 'site'
SOON = date.today() + timedelta(days=3)
LATER = date.today() + timedelta(days=40)

CATEGORIES = {'ai': {'name': 'AI & Machine Learning',
                     'description': 'Artificial intelligence, machine learning, and data science events'},
              'data': {'name': 'Data & Analytics', 'description': 'Data events'}}


def _event(**kw):
    base = {'guid': 'g' * 16, 'title': 'LLM Night', 'date': SOON.isoformat(), 'time': '18:00',
            'url': 'https://example.com/e', 'group': 'AI Tinkerers DC',
            'group_website': 'https://dc.aitinkerers.org', 'location': 'Arlington, VA',
            'categories': ['ai']}
    return {**base, **kw}


EVENTS = [
    _event(),
    _event(guid='h' * 16, title='Agents Workshop', date=LATER.isoformat()),
    _event(guid='i' * 16, title='Vision Talk', group='Bethesda Data Science', group_website=None),
    _event(guid='j' * 16, title='Dashboards', categories=['data']),
]


# ── copy ──────────────────────────────────────────────────────────────────────

def test_copy_uses_seo_file_over_category_name():
    copy = category_copy('ai', CATEGORIES['ai'], {'ai': {'short_name': 'AI', 'phrase': 'DC AI Events'}})
    assert copy['phrase'] == 'DC AI Events'
    assert copy['short_name'] == 'AI'


def test_copy_falls_back_for_a_slug_missing_from_the_file():
    copy = category_copy('data', CATEGORIES['data'], {})
    assert copy == {'short_name': 'Data & Analytics', 'phrase': 'DC Data & Analytics Events',
                    'heading': 'Data & Analytics Events in DC', 'intro': 'Data events'}


def test_site_seo_file_parses_and_only_uses_known_fields():
    data = yaml.safe_load((SITE_DIR / 'category_seo.yaml').read_text())
    allowed = {'short_name', 'phrase', 'heading', 'intro'}
    for slug, entry in data.items():
        assert set(entry) <= allowed, slug
        assert 'DC' in entry['phrase'], slug


# ── supporting blocks ─────────────────────────────────────────────────────────

def test_top_groups_ranks_by_count_then_name():
    groups = top_groups([e for e in EVENTS if 'ai' in e['categories']])
    assert [g['name'] for g in groups] == ['AI Tinkerers DC', 'Bethesda Data Science']
    assert groups[0] == {'name': 'AI Tinkerers DC', 'url': 'https://dc.aitinkerers.org', 'count': 2}
    assert groups[1]['url'] is None


def test_month_breakdown_urls_are_unpadded():
    months = month_breakdown([_event(date='2027-03-04'), _event(date='2027-03-20')], 'ai')
    assert months == [{'name': 'March 2027', 'count': 2, 'url': '/categories/ai/2027/3/'}]


def test_item_list_points_at_event_pages_in_date_order():
    doc = item_list([EVENTS[1], EVENTS[0]], name='DC AI Events',
                    page_url='https://dctech.events/categories/ai/', base_url='https://dctech.events')
    assert doc['@type'] == 'ItemList' and doc['numberOfItems'] == 2
    first = doc['itemListElement'][0]
    assert first['position'] == 1 and first['name'] == 'LLM Night'
    assert first['url'] == f"https://dctech.events/events/{event_slug(EVENTS[0])}/"
    assert '@type' not in first.get('item', {})  # no thin inline Event copies


# ── rendered pages ────────────────────────────────────────────────────────────

@pytest.fixture
def client(monkeypatch):
    for mod in ('calgen.routes.categories', 'calgen.app'):
        monkeypatch.setattr(f'{mod}.get_categories', lambda: CATEGORIES)
    monkeypatch.setattr('calgen.routes.categories.get_events', lambda *a, **k: list(EVENTS))
    monkeypatch.setattr('calgen.routes.categories.get_sidebar_data', lambda **k: None)
    app = create_app(site_dir=str(SITE_DIR))
    app.testing = True
    return app.test_client()


def _jsonld(html):
    return [json.loads(m) for m in re.findall(
        r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]


def test_category_page_is_worded_for_the_search(client):
    html = client.get('/categories/ai/').get_data(as_text=True)
    title = re.search(r'<title>(.*?)</title>', html, re.S).group(1)
    assert title.startswith('DC AI Events:')
    assert '<h1>AI &amp; Machine Learning Events in DC</h1>' in html
    desc = re.search(r'<meta name="description" content="(.*?)"', html, re.S).group(1)
    assert desc.startswith('3 upcoming AI events in Washington, DC')
    assert 'Next up: ' in desc
    # The QC classification note is not shown to readers any more.
    assert 'Artificial intelligence, machine learning, and data science events' not in html


def test_category_page_has_groups_months_and_feeds(client):
    html = client.get('/categories/ai/').get_data(as_text=True)
    assert 'Groups hosting AI events' in html
    assert '<a href="https://dc.aitinkerers.org" rel="noopener">AI Tinkerers DC</a>' in html
    assert f'/categories/ai/{LATER.year}/{LATER.month}/' in html
    assert 'href="feed.ics"' in html


def test_category_page_item_list(client):
    blocks = _jsonld(client.get('/categories/ai/').get_data(as_text=True))
    lists = [b for b in blocks if b.get('@type') == 'ItemList']
    assert len(lists) == 1 and lists[0]['numberOfItems'] == 3
    assert {b['@type'] for b in blocks} == {'ItemList', 'BreadcrumbList'}


def test_category_month_page_uses_phrase(client):
    html = client.get(f'/categories/ai/{SOON.year}/{SOON.month}/').get_data(as_text=True)
    assert re.search(r'<title>DC AI Events in ', html)


def test_homepage_topic_links(monkeypatch):
    monkeypatch.setattr('calgen.app.get_categories', lambda: CATEGORIES)
    monkeypatch.setattr('calgen.routes.listings.get_events', lambda *a, **k: list(EVENTS))
    monkeypatch.setattr('calgen.routes.listings.get_categories_with_event_counts', lambda: [
        {'slug': 'ai', 'name': 'AI & Machine Learning', 'count': 3, 'url': '/categories/ai/'}])
    app = create_app(site_dir=str(SITE_DIR))
    html = app.test_client().get('/').get_data(as_text=True)
    assert 'Browse DC tech events by topic' in html
    assert '<a href="/categories/ai/">DC AI Events</a>' in html


def test_update_post_links_its_topics(monkeypatch):
    from calgen.routes import posts
    monkeypatch.setattr('calgen.app.get_categories', lambda: CATEGORIES)
    monkeypatch.setattr(posts, 'get_categories', lambda: CATEGORIES)
    assert posts._post_topics([*EVENTS, _event(categories=['retired'])]) == [
        {'slug': 'ai', 'count': 3}, {'slug': 'data', 'count': 1}]
