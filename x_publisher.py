#!/usr/bin/env python3
"""RSS -> X, with isolated test history and shared encrypted OAuth state."""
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
MAX_POSTS = min(int(os.environ.get('MAX_POSTS', '10')), 10)
EXPECTED_USER = os.environ.get('X_EXPECTED_USERNAME', '').lstrip('@').lower()
CLIENT_ID = os.environ.get('X_CLIENT_ID', '')


def request(url, method='GET', data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers={
        'User-Agent': 'Statistics-RSS-X-test/1.0', **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            body = response.read()
        return json.loads(body) if url.startswith('https://api.x.com/') else body
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'HTTP {exc.code} from {url.split("?")[0]}') from None


def save_state(cipher, state, message):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_bytes(cipher.encrypt(json.dumps(state).encode('utf-8')))
    subprocess.run(['git', 'add', str(STATE)], check=True)
    if subprocess.run(['git', 'diff', '--cached', '--quiet']).returncode:
        subprocess.run(['git', 'commit', '-m', message], check=True)
        subprocess.run(['git', 'push'], check=True)


def read_feed():
    if FEED.startswith('https://'):
        raw = request(FEED)
    elif FEED == 'x-test-feed.xml' and TEST_MODE:
        raw = Path(FEED).read_bytes()
    else:
        raise RuntimeError('Local RSS file allowed only in isolated test mode')
    root = ET.fromstring(raw)
    if root.tag != 'rss':
        raise RuntimeError('Expected RSS document')
    result = []
    for entry in root.findall('./channel/item'):
        title = (entry.findtext('title') or '').strip()
        link = (entry.findtext('link') or '').strip()
        guid = (entry.findtext('guid') or link).strip()
        if title and guid and link.startswith('https://stat.fi/fi/julkaisu/'):
            result.append({'title': title, 'link': link, 'id': guid})
    if not result:
        raise RuntimeError('No valid RSS entries, refusing to update state')
    return result


def format_post(entry):
    suffix = '\n\n' + entry['link'].removeprefix('https://')
    title = entry['title']
    if len(title) + len(suffix) > 270:
        title = title[:max(0, 269 - len(suffix))].rstrip() + '…'
    return title + suffix


def renew_token(state):
    if not CLIENT_ID:
        raise RuntimeError('Missing X_CLIENT_ID')
    body = urllib.parse.urlencode({
        'grant_type': 'refresh_token',
        'refresh_token': state['refresh_token'],
        'client_id': CLIENT_ID,
    }).encode('ascii')
    result = request('https://api.x.com/2/oauth2/token', method='POST', data=body,
                     headers={'Content-Type': 'application/x-www-form-urlencoded'})
    if not result.get('access_token'):
        raise RuntimeError('Refresh response did not contain an access token')
    state['refresh_token'] = result.get('refresh_token', state['refresh_token'])
    return result['access_token']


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
    pending_key = 'test_pending' if TEST_MODE else 'pending'
    pending = state.get(pending_key)
    if pending:
        raise RuntimeError(
            'UNRESOLVED PUBLISHING: item ' + str(pending.get('id')) +
            '. Check X and reconcile state manually before retrying.'
        )
    already = set(state.get(history_key, []))
    new = [item for item in reversed(items) if item['id'] not in already]
    print(f'New RSS items: {len(new)}; mode={MODE}; test={TEST_MODE}')
    if MODE == 'dry_run':
        for item in new[:MAX_POSTS]:
            print('PREVIEW:', format_post(item))
        return
    if TEST_MODE and (len(new) != 1 or new[0]['id'] != 'x-test-2026-001'):
        raise RuntimeError('Test mode permits exactly one predefined test entry')
    if len(new) > MAX_POSTS:
        raise RuntimeError('Too many new items; refusing bulk publishing')
    if not new:
        return
    if not EXPECTED_USER:
        raise RuntimeError('X_EXPECTED_USERNAME missing')
    access = renew_token(state)
    save_state(cipher, state, 'Rotate X refresh token')
    user = request('https://api.x.com/2/users/me', headers={'Authorization': 'Bearer ' + access})
    username = str(user.get('data', {}).get('username', '')).lower()
    if username != EXPECTED_USER:
        raise RuntimeError(f'Wrong account @{username}; expected @{EXPECTED_USER}')
    for item in new:
        # Persist a fail-closed marker BEFORE making the irreversible API call.
        # If X succeeds but the next git push fails, subsequent runs stop rather
        # than posting the same item again. Manual reconciliation is required.
        state[pending_key] = {'id': item['id'], 'status': 'publishing'}
        save_state(cipher, state, 'Mark X item as publishing')
        body = json.dumps({'text': format_post(item)}, ensure_ascii=False).encode('utf-8')
        result = request('https://api.x.com/2/tweets', method='POST', data=body,
                         headers={'Authorization': 'Bearer ' + access,
                                  'Content-Type': 'application/json'})
        post_id = result.get('data', {}).get('id')
        if not post_id:
            raise RuntimeError('X did not confirm publication; publishing marker retained')
        state.setdefault(history_key, []).append(item['id'])
        state.pop(pending_key, None)
        # A failed commit here is not safe to retry automatically: the remote
        # state retains the pre-publish marker, blocking another post.
        save_state(cipher, state, 'Record published X item')
        print('Published item:', item['id'], 'X post ID:', post_id)


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('ERROR:', str(exc), file=sys.stderr)
        sys.exit(1)
