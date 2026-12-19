"""Classify an ordering notice at the time it was observed, per storefront."""
import re


def listed_hours_status(specifications, at):
    """Compare structured restaurant hours with the observation's local time."""
    weekdays = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
    today = at.strftime('%A')
    yesterday = weekdays[(weekdays.index(today) - 1) % 7]
    minute = at.hour * 60 + at.minute
    known_today = False
    overnight_from_yesterday = False
    incomplete = False
    for row in specifications:
        if not isinstance(row, dict):
            incomplete = True
            continue
        days = row.get('dayOfWeek', [])
        days = days if isinstance(days, list) else [days]
        days = [str(day).rsplit('/', 1)[-1] for day in days]
        opening = re.fullmatch(r'(\d{1,2}):(\d{2})(?::\d{2})?', str(row.get('opens', '')))
        closing = re.fullmatch(r'(\d{1,2}):(\d{2})(?::\d{2})?', str(row.get('closes', '')))
        if not opening or not closing:
            incomplete = True
            continue
        start = int(opening[1]) * 60 + int(opening[2])
        end = int(closing[1]) * 60 + int(closing[2])
        if (int(opening[2]) >= 60 or int(closing[2]) >= 60
                or start >= 1440 or end > 1440 or start == end):
            incomplete = True
            continue
        if today in days:
            known_today = True
            if (start < end and start <= minute < end) or (start > end and minute >= start):
                return 'within_listed_hours'
        if yesterday in days and start > end:
            overnight_from_yesterday = True
            if minute < end:
                return 'within_listed_hours'
    return 'outside_listed_hours' if not incomplete and (known_today or overnight_from_yesterday) else 'unknown'


def hours_observation(specifications, observed_at, source):
    status = listed_hours_status(specifications, observed_at)
    return {'source': source, 'observed_at': observed_at.isoformat(),
            'timezone': str(observed_at.tzinfo), 'specifications': specifications,
            'status': status}


def mark_temporary_closure(record, hours):
    """Only a general ordering refusal during listed hours supports this inference."""
    conflict = record.get('availability') == 'not_accepting_orders' and hours['status'] == 'within_listed_hours'
    record['hours_observation'] = {**hours, 'conflict': conflict}
    if conflict:
        record['operating_status'] = 'temporarily_closed'
