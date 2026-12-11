#!/usr/bin/env python3
"""Statistics Finland X publisher; production cutover on 2026-12-14 08:00 Helsinki."""
import datetime as dt
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from cryptography.fernet import Fernet

STATE = Path('.github/x-publisher-production-state.enc')
FEED = 'https://akinarkisto-eng.github.io/Tilastokeskus_rss/tiedotteet.xml'
PUBLICATIONS_API = 'https://api.stat.fi/content/publications'
CUTOFF = dt.datetime(2026, 12, 14, 6, 0, tzinfo=dt.timezone.utc)
MODE = os.environ.get('MODE', 'dry_run')
MAX_POSTS = 15
EXPECTED_USER = 'tilastokeskus'
EXPECTED_ID = '253837902'
CLIENT_ID = os.environ.get('X_CLIENT_ID', '')


def request(url, method='GET', data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers={
        'User-Agent': 'Statistics-RSS-X-production/1.1', **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            payload = response.read()
        return json.loads(payload) if url.startswith('https://api.x.com/') or url.startswith(PUBLICATIONS_API) else payload
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'HTTP {exc.code} from {url.split("?")[0]}') from None


def save_state(cipher, state, message):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_bytes(cipher.encrypt(json.dumps(state, ensure_ascii=False).encode('utf-8')))
    subprocess.run(['git', 'add', str(STATE)], check=True)
    if subprocess.run(['git', 'diff', '--cached', '--quiet'], check=False).returncode:
        subprocess.run(['git', 'commit', '-m', message], check=True)
        subprocess.run(['git', 'push', 'origin', 'HEAD:main'], check=True)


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
    """Fetch release timestamps for RSS items; fail closed if metadata missing."""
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
        'grant_type': 'refresh_token', 'refresh_token': state['refresh_token'],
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
    if not STATE.exists():
        raise RuntimeError('Production baseline missing; refusing automatic reinitialization')
    state = json.loads(cipher.decrypt(STATE.read_bytes()))
    if not state.get('initialized') or not state.get('refresh_token'):
        raise RuntimeError('Invalid production state')
    if state.get('pending'):
        raise RuntimeError('UNRESOLVED PUBLISHING: ' + str(state['pending'].get('id')))

    items = read_feed()
    dates = published_dates()
    # Validate all feed items before modifying the encrypted state.
    eligible = {item['id']: is_eligible(item, dates) for item in items}
    for item in state.get('queue', []):
        eligible[item['id']] = is_eligible(item, dates)

    seen = set(state.get('seen', []))
    old_queue = state.get('queue', [])
    excluded = [item['id'] for item in items if not eligible[item['id']]]
    seen.update(excluded)
    queue = [item for item in old_queue if eligible[item['id']] and item['id'] not in seen]
    queued_ids = {item['id'] for item in queue}
    for item in reversed(items):
        if eligible[item['id']] and item['id'] not in seen and item['id'] not in queued_ids:
            queue.append(item)
            queued_ids.add(item['id'])
    changed = queue != old_queue or set(state.get('seen', [])) != seen
    state['queue'] = queue
    state['seen'] = list(dict.fromkeys(state.get('seen', []) + excluded))
    if changed:
        save_state(cipher, state, 'Apply X production cutover and update queue')
    print('Cutover: 2026-12-14 08:00 Europe/Helsinki')
    print(f'Queued items: {len(queue)}; this run: {min(len(queue), MAX_POSTS)}; mode={MODE}; account=@{EXPECTED_USER}')
    if MODE == 'live' and dt.datetime.now(dt.timezone.utc) < CUTOFF:
        raise RuntimeError('Production live publishing blocked before 2026-12-14 08:00 Helsinki')
    if MODE == 'dry_run':
        for item in queue[:MAX_POSTS]:
            print('PREVIEW:', format_post(item))
        return
    if not queue:
        return
    access = renew_token(state)
    save_state(cipher, state, 'Rotate production X refresh token')
    user = request('https://api.x.com/2/users/me', headers={'Authorization': 'Bearer ' + access})
    account = user.get('data', {})
    if str(account.get('username', '')).lower() != EXPECTED_USER or str(account.get('id', '')) != EXPECTED_ID:
        raise RuntimeError('Wrong X account; production publication blocked')
    for item in list(queue[:MAX_POSTS]):
        state['pending'] = {'id': item['id'], 'status': 'publishing'}
        save_state(cipher, state, 'Mark production X item as publishing')
        result = request('https://api.x.com/2/tweets', method='POST',
                         data=json.dumps({'text': format_post(item)}, ensure_ascii=False).encode('utf-8'),
                         headers={'Authorization': 'Bearer ' + access, 'Content-Type': 'application/json'})
        post_id = result.get('data', {}).get('id')
        if not post_id:
            raise RuntimeError('X publication not confirmed; publishing marker retained')
        state.setdefault('seen', []).append(item['id'])
        state['queue'] = [entry for entry in state['queue'] if entry['id'] != item['id']]
        state.pop('pending', None)
        save_state(cipher, state, 'Record production X published item')
        print('Published item:', item['id'], 'X post ID:', post_id)
    print('Remaining queued items:', len(state['queue']))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('ERROR:', str(exc), file=sys.stderr)
        sys.exit(1)
