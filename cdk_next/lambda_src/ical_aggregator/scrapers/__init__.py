"""In-repo event scrapers, run by the iCal aggregator for groups whose
`scraper` field names one of them (instead of an `ical` feed URL).

A group can only name a scraper registered here: the field picks code that
ships in this Lambda, never a path or module chosen at runtime.
"""
from .aiga_dc import AigaDcScraper
from .base import BaseScraper, Event, ScraperError, is_dmv_event, to_calendar
from .defensescoop import DefenseScoopScraper

REGISTRY = {
    'aiga-dc': AigaDcScraper,
    'defensescoop': DefenseScoopScraper,
}


def get_scraper(name: str) -> BaseScraper:
    try:
        return REGISTRY[name]()
    except KeyError:
        raise ScraperError(f'unknown scraper {name!r}; known: {sorted(REGISTRY)}') from None


def scrape_calendar(name: str):
    """Run a registered scraper and return (calendar, event_count).

    Applies the DMV filter the old pipeline applied before publishing.
    """
    scraper = get_scraper(name)
    events = scraper.scrape()
    if scraper.dmv_only:
        kept = [e for e in events if is_dmv_event(e)]
        if len(kept) != len(events):
            print(f'  {name}: kept {len(kept)} of {len(events)} events in DC/MD/VA')
        events = kept
    return to_calendar(events, scraper.name), len(events)


__all__ = ['REGISTRY', 'BaseScraper', 'Event', 'ScraperError', 'get_scraper',
           'scrape_calendar']
