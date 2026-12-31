#!/usr/bin/env python3
"""Statistics Finland X publisher with safe state commits and fail-closed posting."""
import datetime as dt
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from cryptography.fernet import Fernet
from x_verify_publication import target_url, verify

STATE = Path('.github/x-publisher-production-state.enc')
FEED = 'https://akinarkisto-eng.github.io/Tilastokeskus_rss/tiedotteet.xml'
PUBLICATIONS_API = 'https://api.stat.fi/content/publications'
CUTOFF = dt.datetime(2026, 12, 14, 6, tzinfo=dt.timezone.utc)
MODE = os.environ.get('MODE', 'dry_run')
MAX_POSTS = 15
EXPECTED_USER = 'tilastokeskus'
EXPECTED_ID = '253837902'
CLIENT_ID = os.environ.get('X_CLIENT_ID', '')


def git(*args, check=True):
    result = subprocess.run(['git', *args], text=True, capture_output=True)
    if check and result.returncode:
        raise RuntimeError(f'git {args[0]} failed: {result.stderr.strip()[:300]}')
    return result


def read_state(cipher):
    if not STATE.is_file():
        raise RuntimeError('Production baseline missing; refusing reinitialization')
    state = json.loads(cipher.decrypt(STATE.read_bytes()))
    if not state.get('initialized') or not state.get('refresh_token'):
        raise RuntimeError('Invalid production state')
    return state


def save_state(cipher, state, message, expected_previous):
    """Save only our encrypted state, retrying branch races without overwriting new state."""
    for attempt in range(1, 7):
        git('fetch', 'origin', 'main')
        git('reset', '--hard', 'origin/main')
        remote_state = read_state(cipher)
        if remote_state != expected_previous:
            raise RuntimeError('Production X state changed concurrently; refusing overwrite')
        STATE.write_bytes(cipher.encrypt(json.dumps(state, ensure_ascii=False).encode('utf-8')))
        git('add', '--', str(STATE))
        git('commit', '-m', message)
        result = git('push', 'origin', 'HEAD:main', check=False)
        if result.returncode == 0:
            return json.loads(json.dumps(state))
        if attempt == 6:
            raise RuntimeError('GitHub push failed after 6 attempts; review pending before retry')
        print(f'GitHub main advanced; retrying state push ({attempt}/6)', flush=True)
        time.sleep(attempt)
    raise RuntimeError('State save failed')


def request(url, method='GET', data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers={
        'User-Agent': 'Statistics-RSS-X-production/1.2', **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            payload = response.read()
        return json.loads(payload) if url.startswith(('https://api.x.com/', PUBLICATIONS_API)) else payload
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'HTTP {exc.code} from {url.split("?")[0]}') from None


def read_feed():
    root = ET.fromstring(request(FEED))
    if root.tag != 'rss':
        raise RuntimeError('Expected RSS document')
    items = []
    for entry in root.findall('./channel/item'):
        title = (entry.findtext('title') or '').strip()
        link = (entry.findtext('link') or '').strip()
        guid = (entry.findtext('guid') or link).strip()
        if title and guid and link.startswith('https://stat.fi/fi/julkaisu/'):
            items.append({'id': guid, 'title': title, 'link': link})
    if not items:
        raise RuntimeError('Empty or invalid feed; state unchanged')
    return items


def published_dates():
    dates = {}
    offset = 0
    for _ in range(20):
        query = urllib.parse.urlencode({
            'endDate': '*', 'startDate': '*', 'statistic': 'all',
            'topic': 'all', 'pubType': 'all', 'published': 'true',
            'start': str(offset), 'rows': '100', 'lang': 'fi',
            'sort': 'desc', 'showTotal': 'true'})
        data = request(PUBLICATIONS_API + '?' + query)
        page = data.get('publications', [])
        if not isinstance(page, list):
            raise RuntimeError('Unexpected publications API response')
        for entry in page:
            if entry.get('id') and entry.get('plannedReleaseDate'):
                dates[entry['id']] = entry['plannedReleaseDate']
        offset += len(page)
        if not page or offset >= int(data.get('count', offset)):
            break
    return dates


def is_eligible(item, dates):
    ident = item['link'].rsplit('/', 1)[-1]
    raw = dates.get(ident)
    if not raw:
        raise RuntimeError('Missing release date for ' + ident + '; refusing to publish')
    try:
        when = dt.datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if when.tzinfo is None:
            raise ValueError('Timezone missing')
    except ValueError:
        raise RuntimeError('Invalid release date for ' + ident) from None
    return when >= CUTOFF


def format_post(item):
    suffix = '\n\n' + item['link'].removeprefix('https://')
    title = item['title']
    if len(title) + len(suffix) > 270:
        title = title[:max(0, 269 - len(suffix))].rstrip() + '…'
    return title + suffix


def renew_token(state):
    if not CLIENT_ID:
        raise RuntimeError('Missing X_CLIENT_ID')
    body = urllib.parse.urlencode({
        'grant_type': 'refresh_token',
        'refresh_token': state['refresh_token'],
        'client_id': CLIENT_ID}).encode('ascii')
    result = request('https://api.x.com/2/oauth2/token', method='POST', data=body,
                     headers={'Content-Type': 'application/x-www-form-urlencoded'})
    if not result.get('access_token'):
        raise RuntimeError('No access token returned')
    state['refresh_token'] = result.get('refresh_token', state['refresh_token'])
    return result['access_token']


def main():
    if MODE not in ('dry_run', 'live'):
        raise RuntimeError('Invalid MODE')
    key = os.environ.get('X_STATE_KEY', '')
    if not key:
        raise RuntimeError('Missing X_STATE_KEY')
    cipher = Fernet(key.encode('ascii'))
    git('fetch', 'origin', 'main')
    git('reset', '--hard', 'origin/main')
    state = read_state(cipher)
    previous = json.loads(json.dumps(state))
    if state.get('pending'):
        pending_id = str(state['pending'].get('id', ''))
        if MODE != 'live':
            raise RuntimeError('UNRESOLVED PUBLISHING (dry_run never reconciles): ' + pending_id)
        bearer = os.environ.get('X_READ_BEARER_TOKEN', '').strip()
        if not bearer:
            raise RuntimeError('UNRESOLVED PUBLISHING; X_READ_BEARER_TOKEN missing: ' + pending_id)
        # A positive exact URL match is evidence of publication. An absent match
        # is inconclusive and MUST NOT clear the pending marker or repost.
        try:
            matches, pages, exhausted = verify(bearer, target_url(pending_id))
        except Exception as exc:
            raise RuntimeError('UNRESOLVED PUBLISHING; X verification failed: ' + str(exc)) from exc
        if not matches:
            raise RuntimeError('UNRESOLVED PUBLISHING; X post not verified: ' + pending_id)
        # Only reconcile the exact pending ID; do not touch other queued items.
        state.setdefault('seen', [])
        if pending_id not in state['seen']:
            state['seen'].append(pending_id)
        state['queue'] = [item for item in state.get('queue', []) if item.get('id') != pending_id]
        state.pop('pending', None)
        previous = save_state(cipher, state, 'Reconcile verified production X post', previous)
        print('RECOVERED verified X publication:', pending_id,
              'X post IDs:', ','.join(m['id'] for m in matches), flush=True)

    items = read_feed()
    dates = published_dates()
    eligible = {item['id']: is_eligible(item, dates) for item in items}
    for item in state.get('queue', []):
        eligible[item['id']] = is_eligible(item, dates)
    old_queue = state.get('queue', [])
    seen = set(state.get('seen', []))
    excluded = [item['id'] for item in items if not eligible[item['id']]]
    seen.update(excluded)
    queue = [item for item in old_queue if eligible[item['id']] and item['id'] not in seen]
    queued_ids = {item['id'] for item in queue}
    for item in reversed(items):
        if eligible[item['id']] and item['id'] not in seen and item['id'] not in queued_ids:
            queue.append(item)
            queued_ids.add(item['id'])
    state['queue'] = queue
    state['seen'] = list(dict.fromkeys(state.get('seen', []) + excluded))
    if state != previous:
        previous = save_state(cipher, state, 'Apply X production cutover and update queue', previous)
    print('Cutover: 2026-12-14 08:00 Europe/Helsinki')
    print(f'Queued items: {len(queue)}; this run: {min(len(queue), MAX_POSTS)}; mode={MODE}; account=@{EXPECTED_USER}', flush=True)
    if MODE == 'dry_run':
        for item in queue[:MAX_POSTS]:
            print('PREVIEW:', format_post(item))
        return
    if dt.datetime.now(dt.timezone.utc) < CUTOFF:
        raise RuntimeError('Production live publishing blocked before cutover')
    if not queue:
        return
    # Refresh token can rotate: persist before any X post.
    access = renew_token(state)
    previous = save_state(cipher, state, 'Rotate production X refresh token', previous)
    user = request('https://api.x.com/2/users/me', headers={'Authorization': 'Bearer ' + access})
    data = user.get('data', {})
    if str(data.get('username', '')).lower() != EXPECTED_USER or str(data.get('id', '')) != EXPECTED_ID:
        raise RuntimeError('Wrong X account; production publication blocked')
    for item in list(queue[:MAX_POSTS]):
        state['pending'] = {'id': item['id'], 'status': 'publishing'}
        previous = save_state(cipher, state, 'Mark production X item as publishing', previous)
        result = request('https://api.x.com/2/tweets', method='POST',
                         data=json.dumps({'text': format_post(item)}, ensure_ascii=False).encode('utf-8'),
                         headers={'Authorization': 'Bearer ' + access, 'Content-Type': 'application/json'})
        post_id = result.get('data', {}).get('id')
        if not post_id:
            raise RuntimeError('X publication not confirmed; publishing marker retained')
        state.setdefault('seen', []).append(item['id'])
        state['queue'] = [entry for entry in state['queue'] if entry['id'] != item['id']]
        state.pop('pending', None)
        previous = save_state(cipher, state, 'Record production X published item', previous)
        print('Published item:', item['id'], 'X post ID:', post_id, flush=True)
    print('Remaining queued items:', len(state['queue']))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('ERROR:', str(exc), file=sys.stderr)
        sys.exit(1)
