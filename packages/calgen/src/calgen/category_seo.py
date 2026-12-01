"""Search-facing copy and supporting blocks for category pages.

A category's `description` (in the DynamoDB-backed _categories export) is a
classification note: the QC and discovery tools read it to decide which events
belong. It is the wrong text for a reader arriving from a search for "DC AI
events", and its name ("AI & Machine Learning") is not what people type. So
the words a category page is found by live separately, in the site's
category_seo.yaml, keyed by slug:

    ai:
      short_name: AI                 # how people say it in a search
      phrase: DC AI Events           # leads the <title>; the topic link text
      heading: AI & Machine Learning Events in DC   # the page's <h1>
      intro: AI meetups, talks ...   # the paragraph under the heading

Every field is optional. A slug missing from the file still gets sensible
copy built from the category name, so adding a category never needs this
file edited first.
"""
import calendar
import os
from collections import Counter
from datetime import date

import yaml

from calgen.event_utils import event_slug

SEO_FILE = 'category_seo.yaml'
TOP_GROUPS_LIMIT = 8
ITEM_LIST_LIMIT = 30


def load_category_seo(site_dir):
    """The site's per-category copy, read once at app creation."""
    path = os.path.join(site_dir, SEO_FILE)
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        data = yaml.safe_load(f) or {}
    return {str(slug): (entry or {}) for slug, entry in data.items()}


def category_copy(slug, category, seo_data):
    """Title, heading and intro wording for one category, with fallbacks."""
    entry = seo_data.get(slug) or {}
    name = category.get('name') or slug
    short_name = entry.get('short_name') or name
    return {
        'short_name': short_name,
        'phrase': entry.get('phrase') or f'DC {short_name} Events',
        'heading': entry.get('heading') or f'{name} Events in DC',
        'intro': entry.get('intro') or category.get('description') or '',
    }


def top_groups(events, limit=TOP_GROUPS_LIMIT):
    """The groups behind the most of these events, busiest first.

    Ties break on name so the block doesn't reshuffle between builds when
    nothing changed (which would also churn the page's sitemap lastmod).
    """
    counts = Counter()
    websites = {}
    for event in events:
        group = (event.get('group') or '').strip()
        if not group:
            continue
        counts[group] += 1
        if event.get('group_website') and group not in websites:
            websites[group] = event['group_website']
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0].casefold()))
    return [{'name': name, 'url': websites.get(name), 'count': count}
            for name, count in ranked[:limit]]


def month_breakdown(events, slug):
    """Upcoming months with at least one of these events, in order."""
    counts = Counter()
    for event in events:
        try:
            d = date.fromisoformat(str(event.get('date') or ''))
        except ValueError:
            continue
        counts[(d.year, d.month)] += 1
    return [{
        'name': f'{calendar.month_name[month]} {year}',
        'count': counts[(year, month)],
        # Unpadded, to match Flask's <int:> converter (see _month_url).
        'url': f'/categories/{slug}/{year}/{month}/',
    } for year, month in sorted(counts)]


def item_list(events, *, name, page_url, base_url, limit=ITEM_LIST_LIMIT):
    """schema.org ItemList of the page's events, each pointing at its page.

    Items are bare ListItems with a url, not inline Events: every event page
    already carries complete Event markup, and a second, thinner copy here
    is what search engines flag as incomplete structured data.
    """
    ordered = sorted(events, key=lambda e: (str(e.get('date') or ''),
                                            str(e.get('time') or '')
                                            if not isinstance(e.get('time'), dict) else '',
                                            e.get('title') or ''))
    items = [{
        '@type': 'ListItem',
        'position': i,
        'url': f'{base_url}/events/{event_slug(e)}/',
        'name': e.get('title') or '',
    } for i, e in enumerate(ordered[:limit], start=1)]
    return {
        '@context': 'https://schema.org',
        '@type': 'ItemList',
        'name': name,
        'url': page_url,
        'numberOfItems': len(events),
        'itemListElement': items,
    }
