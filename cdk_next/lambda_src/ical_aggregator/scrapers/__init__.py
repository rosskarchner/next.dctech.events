"""In-repo event scrapers, run by the iCal aggregator instead of fetching an
`ical` feed URL. A group picks one with either field:

  scraper           the name of a site-specific scraper in REGISTRY
  eventbrite_group  an Eventbrite organizer id, read by EventbriteScraper

Either way the field picks code that ships in this Lambda, never a path or
module chosen at runtime. db.SCRAPER_NAMES lists the same names for the API
and MCP Lambdas, which validate groups but do not bundle the scrapers
(test_scrapers.py keeps the two in step).
"""
from typing import Optional, Tuple, Union

from .afcea import AfceaScraper
from .aiga_dc import AigaDcScraper
from .base import BaseScraper, Event, ScraperError, is_dmv_event, to_calendar
from .defensescoop import DefenseScoopScraper
from .eventbrite import EventbriteScraper
from .govexec import GovExecEventsScraper

REGISTRY = {
    'afcea': AfceaScraper,
    'aiga-dc': AigaDcScraper,
    'defensescoop': DefenseScoopScraper,
    'govexec-events': GovExecEventsScraper,
}


def get_scraper(name: str) -> BaseScraper:
    try:
        return REGISTRY[name]()
    except KeyError:
        raise ScraperError(f'unknown scraper {name!r}; known: {sorted(REGISTRY)}') from None


def for_group(group: dict) -> Optional[Tuple[str, BaseScraper]]:
    """(source key, scraper) for a scraper-sourced group, or None for a feed
    group. The key names the source in the cache meta, so switching a
    group's source forces a fresh scrape."""
    if group.get('scraper') and group.get('eventbrite_group'):
        raise ScraperError("set either 'scraper' or 'eventbrite_group', not both")
    if group.get('scraper'):
        name = group['scraper']
        return name, get_scraper(name)
    if group.get('eventbrite_group'):
        org = str(group['eventbrite_group'])
        return (f'eventbrite:{org}',
                EventbriteScraper(org, group.get('name') or 'Eventbrite'))
    return None


def scrape_calendar(source: Union[str, BaseScraper]):
    """Run a scraper (or a registered one by name); return (calendar, count).

    Applies the scraper's keep() filter (the DMV filter the old pipeline
    applied before publishing).
    """
    scraper = get_scraper(source) if isinstance(source, str) else source
    events = scraper.scrape()
    kept = [e for e in events if scraper.keep(e)]
    if len(kept) != len(events):
        print(f'  {scraper.name}: kept {len(kept)} of {len(events)} events in DC/MD/VA')
    return to_calendar(kept, scraper.name), len(kept)


__all__ = ['REGISTRY', 'BaseScraper', 'Event', 'EventbriteScraper', 'ScraperError',
           'for_group', 'get_scraper', 'scrape_calendar']
