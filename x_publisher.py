#!/usr/bin/env python3
"""X RSS publisher with persistent backlog and fail-closed duplicate protection."""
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

STATE = Path('.github/x-publisher-state.enc')
FEED = os.environ.get('RSS_URL', 'https://akinarkisto-eng.github.io/Tilastokeskus_rss/tiedotteet.xml')
TEST_MODE = os.environ.get('TEST_MODE', 'false').lower() == 'true'
MODE = os.environ.get('MODE', 'dry_run')
MAX_POSTS = min(max(int(os.environ.get('MAX_POSTS', '15')), 1), 15)
EXPECTED_USER = os.environ.get('X_EXPECTED_USERNAME', '').lstrip('@').lower()
CLIENT_ID = os.environ.get('X_CLIENT_ID', '')


def request(url, method='GET', data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers={
        'User-Agent': 'Statistics-RSS-X-test/1.0', **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            payload = response.read()
        return json.loads(payload) if url.startswith('https://api.x.com/') else payload
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'HTTP {exc.code} from {url.split("?")[0]}') from None


def save_state(cipher, state, message):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_bytes(cipher.encrypt(json.dumps(state, ensure_ascii=False).encode('utf-8')))
    subprocess.run(['git', 'add', str(STATE)], check=True)
    if subprocess.run(['git', 'diff', '--cached', '--quiet'], check=False).returncode:
        subprocess.run(['git', 'commit', '-m', message], check=True)
        subprocess.run(['git', 'push'], check=True)


def read_feed():
    if FEED.startswith('https://'):
        raw = request(FEED)
    elif TEST_MODE and FEED == 'x-test-feed.xml':
        raw = Path(FEED).read_bytes()
    else:
        raise RuntimeError('Unsupported feed source')
    root = ET.fromstring(raw)
    if root.tag != 'rss':
        raise RuntimeError('Expected RSS document')
    result = []
    for entry in root.findall('./channel/item'):
        title = (entry.findtext('title') or '').strip()
        link = (entry.findtext('link') or '').strip()
        guid = (entry.findtext('guid') or link).strip()
        if title and guid and link.startswith('https://stat.fi/fi/julkaisu/'):
            result.append({'id': guid, 'title': title, 'link': link})
    if not result:
        raise RuntimeError('Empty or invalid feed; state unchanged')
    return result


def format_post(item):
    suffix = '\n\n' + item['link'].removeprefix('https://')
    title = item['title']
    if len(title) + len(suffix) > 270:
        title = title[:max(0, 269 - len(suffix))].rstrip() + '…'
    return title + suffix


def renew_token(state):
    if not CLIENT_ID:
        raise RuntimeError('Missing X_CLIENT_ID')
    data = urllib.parse.urlencode({
        'grant_type': 'refresh_token',
        'refresh_token': state['refresh_token'],
        'client_id': CLIENT_ID,
    }).encode('ascii')
    result = request('https://api.x.com/2/oauth2/token', method='POST', data=data,
                     headers={'Content-Type': 'application/x-www-form-urlencoded'})
    if not result.get('access_token'):
        raise RuntimeError('No access token returned')
    state['refresh_token'] = result.get('refresh_token', state['refresh_token'])
    return result['access_token']


def merge_queue(state, items, history_key, queue_key):
    seen = set(state.get(history_key, []))
    queued = state.setdefault(queue_key, [])
    queued_ids = {item['id'] for item in queued}
    # RSS is newest first; append older items first to preserve publication order.
    for item in reversed(items):
        if item['id'] not in seen and item['id'] not in queued_ids:
            queued.append(item)
            queued_ids.add(item['id'])
    return queued


def main():
    if MODE not in ('dry_run', 'live'):
        raise RuntimeError('Invalid MODE')
    key = os.environ.get('X_STATE_KEY', '')
    if not key:
        raise RuntimeError('Missing X_STATE_KEY')
    cipher = Fernet(key.encode('ascii'))
    if STATE.exists():
        state = json.loads(cipher.decrypt(STATE.read_bytes()))
    else:
        initial = os.environ.get('X_INITIAL_REFRESH_TOKEN', '')
        if not initial:
            raise RuntimeError('Missing initial refresh token')
        state = {'refresh_token': initial, 'seen': [], 'initialized': False}
    items = read_feed()
    if not TEST_MODE and not state.get('initialized', False):
        state['seen'] = list(dict.fromkeys(item['id'] for item in items))
        state['initialized'] = True
        save_state(cipher, state, 'Initialize X publisher baseline')
        print(f'Baseline initialized: {len(state["seen"])} items; no posts made.')
        return

    history_key = 'test_seen' if TEST_MODE else 'seen'
    queue_key = 'test_queue' if TEST_MODE else 'queue'
    pending_key = 'test_pending' if TEST_MODE else 'pending'
    if state.get(pending_key):
        raise RuntimeError('UNRESOLVED PUBLISHING: ' + str(state[pending_key].get('id')) +
                           '; check X and reconcile manually before retry')
    old_queue_ids = [entry['id'] for entry in state.get(queue_key, [])]
    queued = merge_queue(state, items, history_key, queue_key)
    print(f'Queued items: {len(queued)}; this run: {min(len(queued), MAX_POSTS)}; mode={MODE}; test={TEST_MODE}')
    if MODE == 'dry_run':
        for item in queued[:MAX_POSTS]:
            print('PREVIEW:', format_post(item))
        return

    # Persist the entire backlog before any network publishing call.
    if not queued:
        return
    if [entry['id'] for entry in queued] != old_queue_ids:
        save_state(cipher, state, 'Queue new X RSS items')
    if not EXPECTED_USER:
        raise RuntimeError('X_EXPECTED_USERNAME missing')
    if TEST_MODE and (len(queued) != 1 or queued[0]['id'] != 'x-test-2026-001'):
        raise RuntimeError('Test mode only permits the predefined test item')

    access = renew_token(state)
    save_state(cipher, state, 'Rotate X refresh token')
    user = request('https://api.x.com/2/users/me', headers={'Authorization': 'Bearer ' + access})
    actual = str(user.get('data', {}).get('username', '')).lower()
    if actual != EXPECTED_USER:
        raise RuntimeError(f'Wrong X account @{actual}; expected @{EXPECTED_USER}')

    for item in list(queued[:MAX_POSTS]):
        state[pending_key] = {'id': item['id'], 'status': 'publishing'}
        save_state(cipher, state, 'Mark X item as publishing')
        result = request('https://api.x.com/2/tweets', method='POST',
                         data=json.dumps({'text': format_post(item)}, ensure_ascii=False).encode('utf-8'),
                         headers={'Authorization': 'Bearer ' + access, 'Content-Type': 'application/json'})
        post_id = result.get('data', {}).get('id')
        if not post_id:
            raise RuntimeError('X publication not confirmed; publishing marker retained')
        state.setdefault(history_key, []).append(item['id'])
        state[queue_key] = [entry for entry in state[queue_key] if entry['id'] != item['id']]
        state.pop(pending_key, None)
        save_state(cipher, state, 'Record published X item')
        print('Published item:', item['id'], 'X post ID:', post_id)
    print('Remaining queued items:', len(state[queue_key]))


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('ERROR:', str(exc), file=sys.stderr)
        sys.exit(1)
