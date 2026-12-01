#!/usr/bin/env python3
"""Fail-closed, explicit AIR-end event preparation. Never infers an end from absence.
Official UkraineAlarm API variant: the key allows about ONE request per minute, so each
collector run makes a single request and a candidate is confirmed by its exact-area history
(explicit end time) plus the national snapshot that produced the candidate (area not active).
Not enabled by default. Runner integration requires release review.
"""
from __future__ import annotations
import hashlib
from datetime import datetime, timezone, timedelta

MAX_EVENT_AGE = 420      # end must be at most 7 min old when verified (snapshot, then one history call per candidate)
EVENT_TTL = 150          # a verified notice stays displayable for 150 s
MAX_SNAPSHOT_GAP = 150
DISPLAY_FRESHNESS = 90
MAX_CANDIDATES = 3
SOURCE = 'UkraineAlarm official API'


def timestamp(value):
    if not isinstance(value, str):
        raise ValueError('timestamp must be an ISO8601 string')
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('timezone required')
    return result.astimezone(timezone.utc)


def iso(value):
    return value.astimezone(timezone.utc).isoformat().replace('+00:00', 'Z')


def age(now, value):
    return (now - timestamp(value)).total_seconds()


def region_index(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get('states'), list):
        raise ValueError('invalid region tree')
    result = {}
    def walk(node, ancestors):
        rid = node.get('regionId')
        if not isinstance(rid, str) or not rid or rid in result:
            raise ValueError('invalid or duplicate region identity')
        if not node.get('regionName') or node.get('regionType') not in ('State', 'District', 'Community'):
            raise ValueError('invalid region metadata')
        result[rid] = dict(id=rid, name_uk=node['regionName'], name_en=node.get('regionEngName') or '',
                           scope=node['regionType'], ancestors=list(ancestors))
        children = node.get('regionChildIds', [])
        if not isinstance(children, list):
            raise ValueError('invalid children')
        for child in children:
            if not isinstance(child, dict):
                raise ValueError('invalid child')
            walk(child, ancestors + [rid])
    for root in payload['states']:
        walk(root, [])
    if len(result) < 20:
        raise ValueError('incomplete region tree')
    return result


def active_snapshot(payload, regions, now):
    """Use the alert's own region ID, not the outer display group's region ID."""
    if not isinstance(payload, list) or not payload:
        # Empty national snapshot is unverifiable without separate coverage proof.
        raise ValueError('empty or malformed national snapshot')
    out = {}
    for row in payload:
        if not isinstance(row, dict) or not isinstance(row.get('activeAlerts'), list):
            raise ValueError('malformed active row')
        if str(row.get('regionId')) not in regions:
            raise ValueError('unknown outer region')
        for alert in row['activeAlerts']:
            if not isinstance(alert, dict):
                raise ValueError('malformed alert')
            rid, kind = alert.get('regionId'), alert.get('type')
            if rid not in regions or not isinstance(kind, str) or not kind:
                raise ValueError('unknown alert identity or type')
            start = timestamp(alert.get('lastUpdate'))
            if start > now:
                raise ValueError('future active timestamp')
            key = rid + ':' + kind
            entry = dict(region_id=rid, alert_type=kind, start=iso(start))
            if key in out and out[key] != entry:
                raise ValueError('conflicting duplicate active identity')
            out[key] = entry
    return out


def related(a, b, regions):
    return a == b or a in regions[b]['ancestors'] or b in regions[a]['ancestors']


def candidates(previous, current, now):
    if not isinstance(previous, dict) or previous.get('schema') != 1:
        return []
    try:
        if not 0 <= age(now, previous['checked_at']) <= MAX_SNAPSHOT_GAP:
            return []
        old = previous['active']
        if not isinstance(old, dict):
            return []
        return [entry for key, entry in old.items()
                if entry.get('alert_type') == 'AIR' and key not in current][:MAX_CANDIDATES]
    except (KeyError, ValueError, TypeError):
        return []


def explicit_end(candidate, history, current, regions, now, seen):
    rid = candidate['region_id']
    if rid not in regions:
        raise ValueError('unknown candidate')
    # An active parent, child, or other alert type in this area suppresses green.
    if any(related(rid, v['region_id'], regions) for v in current.values()):
        raise ValueError('covering, child or same-area alert remains active')
    if not isinstance(history, list) or len(history) != 1 or history[0].get('regionId') != rid:
        raise ValueError('history scope mismatch')
    alarms = history[0].get('alarms')
    if not isinstance(alarms, list):
        raise ValueError('malformed history')
    matches = [a for a in alarms if isinstance(a, dict) and a.get('regionId') == rid
               and a.get('alertType') == 'AIR'
               and timestamp(a.get('startDate')) == timestamp(candidate['start'])]
    if len(matches) != 1:
        raise ValueError('missing or ambiguous exact active-event match')
    alarm = matches[0]
    if alarm.get('isContinue') is not False:
        raise ValueError('event is not explicitly completed')
    start, end = timestamp(alarm.get('startDate')), timestamp(alarm.get('endDate'))
    if end <= start or not 0 <= (now - end).total_seconds() <= MAX_EVENT_AGE:
        raise ValueError('old, future or invalid end time')
    # Detect newer/continuing AIR records even if national snapshot has lagged.
    for other in alarms:
        if not isinstance(other, dict):
            raise ValueError('malformed history row')
        if other.get('regionId') != rid:
            raise ValueError('mixed-scope history')
        if other.get('alertType') == 'AIR' and timestamp(other.get('startDate')) > start:
            raise ValueError('newer alert supersedes end')
    eid = hashlib.sha256((rid + '|AIR|' + iso(start) + '|' + iso(end)).encode()).hexdigest()[:24]
    if eid in seen:
        raise ValueError('already emitted')
    meta = regions[rid]
    return dict(id=eid, region_id=rid, region_type=meta['scope'], area_uk=meta['name_uk'],
                area_en=meta['name_en'], alert_type='AIR', start_at=iso(start), ended_at=iso(end),
                verified_at=iso(now), expires_at=iso(now + timedelta(seconds=EVENT_TTL)),
                source=SOURCE,
                source_url='https://api.ukrainealarm.com/api/v3/alerts/regionHistory?regionId=' + rid)


def snapshot_step(previous, payload, regions, now):
    """One national snapshot. Returns (state, pending_candidates). Disappearance only nominates."""
    current = active_snapshot(payload, regions, now)
    pending = candidates(previous, current, now)
    return dict(schema=1, checked_at=iso(now), active=current,
                pending=pending, seen=prune_seen(previous, now)), pending


def prune_seen(previous, now):
    seen = dict(previous.get('seen', {})) if isinstance(previous, dict) else {}
    return {k: v for k, v in seen.items() if 0 <= age(now, v) <= 86400}


def history_step(state, history, regions, now):
    """One exact-area history check for the first pending candidate. Returns (state, event|None, reason|None)."""
    pending = list(state.get('pending', []))
    if not pending:
        return state, None, None
    item = pending.pop(0)
    state = dict(state, pending=pending)
    try:
        event = explicit_end(item, history, state['active'], regions, now, state['seen'])
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        return state, None, dict(region_id=item.get('region_id'), reason=str(exc))
    state['seen'] = dict(state['seen'], **{event['id']: iso(now)})
    return state, event, None
