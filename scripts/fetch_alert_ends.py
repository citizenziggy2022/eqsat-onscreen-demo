#!/usr/bin/env python3
"""Opt-in adapter for the OFFICIAL UkraineAlarm API (key in UKRAINEALARM_KEY, never printed or written).

The key allows about one request per minute, so every run makes AT MOST ONE request:
  1. no cached region tree        -> GET regions (cached in alert-ends-regions.json)
  2. candidates are pending       -> GET alerts/regionHistory?regionId=<first candidate>
  3. otherwise                    -> GET alerts (national snapshot; disappearances nominate candidates)
Green is published only when exact-area history shows the matching event explicitly completed.
Output: alert-ends.json (public status + events) and alert-ends-state.json (collector baseline).
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from alert_ends_core import region_index, snapshot_step, history_step, iso, timestamp

BASE = 'https://api.ukrainealarm.com/api/v3/'
MIN_GAP = 60.5


class Throttled(Exception):
    pass


def get(path, key):
    req = urllib.request.Request(BASE + path, headers={
        'Authorization': key, 'Accept': 'application/json',
        'User-Agent': 'eqsat-onscreen/1.0 (+https://citizenziggy2022.github.io/eqsat-onscreen-demo/)'})
    try:
        with urllib.request.urlopen(req, timeout=15) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            raise Throttled()
        raise


def atomic(path, value):
    path = Path(path)
    temporary = path.with_suffix(path.suffix + '.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding='utf-8')
    os.replace(temporary, path)


def load(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def document(state, events, rejected, health, now, regions=None):
    active = []
    for v in state.get('active', {}).values():
        anc = regions[v['region_id']]['ancestors'] if regions and v['region_id'] in regions else []
        active.append(dict(v, ancestors=anc))
    return dict(schema=1, checked_at=iso(now), source='UkraineAlarm official API', health=health,
                events=events, active=active, rejected=rejected,
                coverage='Explicit matching AIR ends only (history-confirmed); unsupported, stale or throttled areas are suppressed.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--enabled', action='store_true')
    parser.add_argument('--out', default='alert-ends.json')
    parser.add_argument('--state', default='alert-ends-state.json')
    parser.add_argument('--regions', default='alert-ends-regions.json')
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    key = os.environ.get('UKRAINEALARM_KEY', '')
    if not args.enabled or not key:
        atomic(args.out, dict(schema=1, checked_at=iso(now), health='disabled', events=[], active=[]))
        return 0
    state = load(args.state)
    old_events = [e for e in load(args.out).get('events', []) if isinstance(e, dict)
                  and e.get('expires_at') and timestamp(e['expires_at']) > now]
    # Respect the one-request-per-minute allowance across runs.
    last = state.get('last_request_at')
    if last:
        gap = (now - timestamp(last)).total_seconds()
        if 0 <= gap < MIN_GAP:
            if MIN_GAP - gap <= 8:
                time.sleep(MIN_GAP - gap)
                now = datetime.now(timezone.utc)
            else:
                return 0
    try:
        regions_doc = load(args.regions)
        try:
            regions = region_index(regions_doc) if regions_doc else None
        except ValueError:
            regions = None
        stamp = dict(last_request_at=iso(now))
        if regions is None:
            raw = get('regions', key)
            region_index(raw)  # validate before caching
            atomic(args.regions, raw)
            atomic(args.state, dict(state, **stamp))
            atomic(args.out, document(state, old_events, [], 'ok', now))
            return 0
        if state.get('pending'):
            rid = state['pending'][0]['region_id']
            if not rid.isdigit():
                raise ValueError('non-numeric source identity')
            history = get('alerts/regionHistory?regionId=' + rid, key)
            now = datetime.now(timezone.utc)
            state, event, reason = history_step(state, history, regions, now)
            events = old_events + ([event] if event else [])
            atomic(args.state, dict(state, **stamp))
            atomic(args.out, document(state, events, [reason] if reason else [], 'ok', now, regions))
            return 0
        payload = get('alerts', key)
        now = datetime.now(timezone.utc)
        new_state, pending = snapshot_step(state, payload, regions, now)
        atomic(args.state, dict(new_state, **stamp))
        atomic(args.out, document(new_state, old_events, [], 'ok', now, regions))
        return 0
    except Throttled:
        atomic(args.state, dict(state, last_request_at=iso(datetime.now(timezone.utc))))
        atomic(args.out, document(state, old_events, [], 'throttled', now))
        print('alert end verification throttled', file=sys.stderr)
        return 0
    except Exception as exc:
        # Fail closed: drop the baseline so recovery cannot turn an old disappearance into an event.
        now = datetime.now(timezone.utc)
        atomic(args.out, dict(schema=1, checked_at=iso(now), health='unavailable', events=[], active=[],
                              error=type(exc).__name__))
        atomic(args.state, dict(schema=1, checked_at=iso(now), active={}, seen=state.get('seen', {}) if isinstance(state, dict) else {},
                                pending=[], last_request_at=iso(now)))
        print('alert end verification unavailable: ' + type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
