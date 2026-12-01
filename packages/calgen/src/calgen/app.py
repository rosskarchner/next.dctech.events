"""calgen's Flask app factory.

Every resource-specific view function has moved into calgen.routes.* — see
that package's common.py for why the shared data/filter/format layer lives
there instead of being duplicated per resource module. What's left here is
genuinely app-wide: the factory itself, the two routes with no real
"resource" of their own (robots.txt, the 404 page), and the context
processor every template depends on.

The import block below re-exports exactly the names 5 of this package's 16
test files reach into via `from calgen.app import NAME` or
`monkeypatch.setattr('calgen.app.NAME', ...)` — moving one of these without
keeping it resolvable as calgen.app.NAME wouldn't fail those tests loudly
(setattr succeeds on any attribute); it would just silently stop them
testing anything real. Nothing else needs to be re-exported here — anything
else a caller needs (freeze.py included) imports directly from
calgen.routes.common or the specific resource module.
"""
from flask import Flask, render_template, send_from_directory
from jinja2 import FileSystemLoader
import json
import os
from datetime import datetime

from calgen.site_config import get_config
from calgen.structured import iso_local
from calgen.regions import load_region_plugin  # noqa: E402

from calgen.routes.common import (
    get_events, get_event_by_slug, get_categories,
    filter_events_to_upcoming_days, prepare_events_by_day, local_tz,
    get_week_identifier,
)
from calgen.routes.listings import filter_in_person_events, get_recently_added_count

from calgen.routes import groups as _groups_routes
from calgen.routes import events as _events_routes
from calgen.routes import locations as _locations_routes
from calgen.routes import categories as _categories_routes
from calgen.routes import feeds as _feeds_routes
from calgen.routes import posts as _posts_routes
from calgen.routes import newsletter as _newsletter_routes
from calgen.routes import listings as _listings_routes
from calgen.routes import sponsors as _sponsors_routes
from calgen.routes import highlights as _highlights_routes
from calgen import indexnow as _indexnow
from calgen.category_seo import category_copy, load_category_seo


def create_app(site_dir=None):
    """
    Create and return a configured Flask application.

    site_dir: path to the site directory (defaults to CWD). Templates and
    static files are read from {site_dir}.
    """
    if site_dir is None:
        site_dir = os.getcwd()
    site_dir = os.path.abspath(site_dir)

    static_dir = os.path.join(site_dir, 'static')
    app = Flask(
        __name__,
        static_folder=static_dir if os.path.exists(static_dir) else None,
    )
    # Templates live in the site directory only. calgen used to ship a
    # fallback set, but every one of them was shadowed by site/templates,
    # which made edits to the packaged copies silently do nothing.
    app.jinja_loader = FileSystemLoader(os.path.join(site_dir, 'templates'))
    app.region_plugin = load_region_plugin(site_dir)
    app.category_icon_slugs = _load_category_icon_slugs(static_dir)
    # Search-facing wording per category; see calgen.category_seo.
    app.category_seo = load_category_seo(site_dir)
    # Lets any template word a link to a category the way people search for
    # it ("DC AI Events"), e.g. the homepage's topic list.
    app.jinja_env.globals['category_copy'] = lambda slug: category_copy(
        slug, get_categories().get(slug) or {}, app.category_seo)

    # Listing pages' JSON-LD needs the same offset-qualified times as the
    # event page; see calgen.structured.iso_local.
    app.jinja_env.filters['iso_local'] = iso_local

    _register_routes(app)
    _groups_routes.register_routes(app)
    _events_routes.register_routes(app)
    _locations_routes.register_routes(app)
    _categories_routes.register_routes(app)
    _feeds_routes.register_routes(app)
    _posts_routes.register_routes(app)
    _newsletter_routes.register_routes(app)
    _listings_routes.register_routes(app)
    _sponsors_routes.register_routes(app)
    _highlights_routes.register_routes(app)
    _indexnow.register_routes(app)
    return app


def _register_routes(app):
    """Attach this module's own routes — everything else is a resource
    module's register_routes(app), called from create_app() above."""

    @app.context_processor
    def inject_config():
        cfg = get_config()
        plugin = app.region_plugin
        nav_locations = (
            [{'state': r['slug'], 'name': r['name']} for r in plugin.list_regions()]
            if plugin else []
        )
        sponsors = _load_sponsors()
        return {
            'site_name': cfg.get('site_name', 'Tech Events'),
            'tagline': cfg.get('tagline', 'Technology conferences and meetups'),
            'base_url': cfg.get('base_url', ''),
            'add_events_link': cfg.get('add_events_link', ''),
            'add_groups_link': cfg.get('add_groups_link', ''),
            'newsletter_signup_link': cfg.get('newsletter_signup_link', ''),
            'edit_home_link': cfg.get('edit_home_link', ''),
            'sponsors': sponsors,
            # This week's sponsor for the header and newsletter, chosen in the
            # site's timezone so the Monday-morning build flips it on time.
            'current_sponsor': sponsor_for_week(
                get_week_identifier(datetime.now(local_tz).date()), sponsors),
            'sponsor_for_week': lambda week_id: sponsor_for_week(week_id, sponsors),
            # Fills the header and newsletter slot in an unsponsored week.
            'house_sponsor': cfg.get('sponsorship_house_ad') or None,
            'categories': get_categories(),
            'nav_locations': nav_locations,
            'category_icon_slugs': app.category_icon_slugs,
        }

    @app.route("/robots.txt")
    def robots_txt():
        return send_from_directory(app.static_folder, 'robots.txt')

    @app.route('/404.html')
    def not_found_page():
        return render_template('404.html')


def _load_category_icon_slugs(static_dir):
    """Category slugs with a 64x64 icon at static/images/categories/<slug>.png.

    Read once at app creation — icon set only changes when someone adds a
    file and rebuilds, not per-request.
    """
    icons_dir = os.path.join(static_dir, 'images', 'categories')
    if not os.path.isdir(icons_dir):
        return set()
    return {
        os.path.splitext(fname)[0]
        for fname in os.listdir(icons_dir)
        if fname.lower().endswith('.png')
    }


def sponsor_for_week(week_id, sponsors=None):
    """The sponsorship for ISO week `week_id` ('2026-W45'), or None.

    `_data/sponsors.json` holds approved sponsorships only — the export
    filters out anything unreviewed — so presence here means "show it".
    """
    if sponsors is None:
        sponsors = _load_sponsors()
    for sponsor in sponsors:
        if sponsor.get('week_id') == week_id:
            return sponsor
    return None


def _load_sponsors():
    sponsors_file = os.path.join('_data', 'sponsors.json')
    if not os.path.exists(sponsors_file):
        return []
    try:
        with open(sponsors_file, 'r') as f:
            return json.load(f)
    except Exception as e:
        print(f"Error loading sponsors: {e}")
        return []
