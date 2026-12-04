"""Email a daily summary of the moderation queue.

Ported from the old TypeScript app's queue_notification Lambda, which ran
daily until dctech-events-api was deleted on 2026-08-02. That version
counted pending drafts in the old `dctech-events` table and emailed a bare
count; this one reads the current table and lists what is actually waiting,
so the mail is useful without opening the queue.

Also lists groups whose event source (iCal feed or in-repo scraper) has
failed every run for a day or more, from the iCal aggregator's
SOURCEHEALTH# record (next_dctech_events-vij.6). A broken scraper otherwise
keeps serving its last good events and nobody notices.

Sends nothing when there is neither — a daily "0 pending" mail trains you
to ignore it.
"""
import os
from datetime import datetime, timedelta, timezone

import boto3

import db

ses = boto3.client('ses')

ADMIN_EMAIL = os.environ.get('ADMIN_EMAIL', 'ross@karchner.com')
SENDER_EMAIL = os.environ.get('SENDER_EMAIL', 'noreply@dctech.events')
QUEUE_URL = os.environ.get('QUEUE_URL', 'https://dctech.events/edit/queue.html')


def _format(drafts):
    lines = []
    for d in drafts:
        kind = d.get('draft_type', 'event')
        label = d.get('title') or d.get('name') or '(untitled)'
        when = f" on {d['date']}" if d.get('date') else ''
        who = d.get('submitter_email') or 'unknown'
        lines.append(f"  - [{kind}] {label}{when}\n      from {who}, submitted {d.get('created_at', '?')}")
    return '\n'.join(lines)


# The aggregator runs every 4 hours and a scraper retries on each run after
# a failure, so a day is about six failed attempts in a row.
FAILING_FOR = timedelta(hours=24)


def failing_sources(health, now=None, failing_for=FAILING_FOR):
    """Groups whose source has failed continuously for failing_for or more."""
    now = now or datetime.now(timezone.utc)
    out = []
    for gid, h in sorted(health.items()):
        try:
            since = datetime.fromisoformat(h['first_failure'])
        except (KeyError, TypeError, ValueError):
            continue
        if now - since >= failing_for:
            out.append((gid, h))
    return out


def _format_failing(failing):
    return '\n'.join(
        f"  - {gid}: failing since {h['first_failure']} ({h.get('failures', '?')} runs)\n"
        f"      {h.get('last_error', '')}"
        for gid, h in failing)


def lambda_handler(event, context):
    event = event or {}
    drafts = db.get_drafts_by_status('pending')
    count = len(drafts)
    failing_for = FAILING_FOR
    if event.get('dry_run') and event.get('failing_for_hours') is not None:
        # Lets a dry run show the failing-sources section without waiting a
        # day; the scheduled (sending) run always uses FAILING_FOR.
        failing_for = timedelta(hours=float(event['failing_for_hours']))
    failing = failing_sources(db.get_source_health(), failing_for=failing_for)

    if not count and not failing:
        print('No pending submissions or failing sources; no mail sent.')
        return {'sent': False, 'count': 0, 'failing': 0}

    noun = 'submission' if count == 1 else 'submissions'
    parts, sections = [], []
    if count:
        parts.append(f'{count} pending {noun}')
        sections.append(f'{count} {noun} awaiting review:\n\n'
                        f'{_format(drafts)}\n\n'
                        f'Review them at {QUEUE_URL}\n')
    if failing:
        gnoun = 'group source' if len(failing) == 1 else 'group sources'
        parts.append(f'{len(failing)} failing {gnoun}')
        sections.append(f'{len(failing)} {gnoun} failing for a day or more; their '
                        'last good events are still listed:\n\n'
                        f'{_format_failing(failing)}\n\n'
                        'Check the iCal aggregator log, then fix the scraper or feed, '
                        'or deactivate the group.\n')
    subject = ', '.join(parts) + ' on DC Tech Events'
    body = '\n'.join(sections)

    if event.get('dry_run'):
        print(f'[dry-run] subject: {subject}\n{body}')
        return {'sent': False, 'count': count, 'failing': len(failing), 'dry_run': True,
                'subject': subject, 'body': body}

    ses.send_email(
        Source=SENDER_EMAIL,
        Destination={'ToAddresses': [ADMIN_EMAIL]},
        Message={'Subject': {'Data': subject},
                 'Body': {'Text': {'Data': body}}},
    )
    print(f'Sent queue notification to {ADMIN_EMAIL} ({count} pending, {len(failing)} failing)')
    return {'sent': True, 'count': count, 'failing': len(failing)}
