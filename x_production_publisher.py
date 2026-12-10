#!/usr/bin/env python3
"""Isolated production X RSS publisher. Never reads the personal account state."""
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
MODE = os.environ.get('MODE', 'dry_run')
MAX_POSTS = 15
EXPECTED_USER = 'tilastokeskus'
EXPECTED_ID = '253837902'
CLIENT_ID = os.environ.get('X_CLIENT_ID', '')


def request(url, method='GET', data=None, headers=None):
    req = urllib.request.Request(url, data=data, method=method, headers={
        'User-Agent': 'Statistics-RSS-X-production/1.0', **(headers or {})})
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
            raise RuntimeError('Missing initial production refresh token')
        items = read_feed()
        state = {'refresh_token': initial, 'seen': list(dict.fromkeys(i['id'] for i in items)),
                 'queue': [], 'initialized': True}
        save_state(cipher, state, 'Initialize production X baseline')
        print(f'Production baseline initialized: {len(state["seen"])} items; no posts made.')
        return
    if not state.get('initialized'):
        raise RuntimeError('Production baseline missing; stop and investigate')
    if state.get('pending'):
        raise RuntimeError('UNRESOLVED PUBLISHING: ' + str(state['pending'].get('id')))
    items = read_feed()
    seen = set(state.get('seen', []))
    queue = state.setdefault('queue', [])
    previous_ids = [i['id'] for i in queue]
    queued_ids = set(previous_ids)
    for item in reversed(items):
        if item['id'] not in seen and item['id'] not in queued_ids:
            queue.append(item)
            queued_ids.add(item['id'])
    print(f'Queued items: {len(queue)}; this run: {min(len(queue), MAX_POSTS)}; mode={MODE}; account=@{EXPECTED_USER}')
    if MODE == 'dry_run':
        for item in queue[:MAX_POSTS]:
            print('PREVIEW:', format_post(item))
        return
    if not queue:
        return
    if [i['id'] for i in queue] != previous_ids:
        save_state(cipher, state, 'Queue new production X RSS items')
    access = renew_token(state)
    save_state(cipher, state, 'Rotate production X refresh token')
    user = request('https://api.x.com/2/users/me', headers={'Authorization': 'Bearer ' + access})
    data = user.get('data', {})
    if str(data.get('username', '')).lower() != EXPECTED_USER or str(data.get('id', '')) != EXPECTED_ID:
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
