#!/usr/bin/env python3
"""X RSS publisher. No automatic posting until MODE=live and baseline exists."""
import base64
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

FEED = os.environ.get('RSS_URL', 'https://akinarkisto-eng.github.io/Tilastokeskus_rss/tiedotteet.xml')
STATE = Path('.github/x-publisher-state.enc')
MODE = os.environ.get('MODE', 'dry_run')
MAX_POSTS = min(int(os.environ.get('MAX_POSTS', '2')), 5)
CLIENT_ID = os.environ.get('X_CLIENT_ID', '')
KEY = os.environ.get('X_STATE_KEY', '')
INITIAL_REFRESH = os.environ.get('X_INITIAL_REFRESH_TOKEN', '')
EXPECTED_USER = os.environ.get('X_EXPECTED_USERNAME', '').lstrip('@').lower()


def request(url, *, method='GET', data=None, headers=None):
    hdr = {'User-Agent': 'Statistics-RSS-X-test/1.0', **(headers or {})}
    payload = None if data is None else data
    req = urllib.request.Request(url, data=payload, headers=hdr, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode('utf-8')) if url.startswith('https://api.x.com') else r.read()
    except urllib.error.HTTPError as e:
        # Do not echo server response, which may contain sensitive data.
        raise RuntimeError(f'HTTP {e.code} calling {url.split("?")[0]}') from None


def git_save(message):
    subprocess.run(['git', 'add', str(STATE)], check=True)
    changed = subprocess.run(['git', 'diff', '--cached', '--quiet']).returncode != 0
    if changed:
        subprocess.run(['git', 'commit', '-m', message], check=True)
        subprocess.run(['git', 'push'], check=True)


def load_state(cipher):
    if STATE.exists():
        return json.loads(cipher.decrypt(STATE.read_bytes()).decode('utf-8'))
    if not INITIAL_REFRESH:
        raise RuntimeError('Missing initial refresh token. Set X_INITIAL_REFRESH_TOKEN secret.')
    return {'refresh_token': INITIAL_REFRESH, 'seen': [], 'initialized': False}


def save_state(cipher, state, message):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_bytes(cipher.encrypt(json.dumps(state, ensure_ascii=False).encode('utf-8')))
    git_save(message)


def refresh_token(state):
    if not CLIENT_ID: raise RuntimeError('X_CLIENT_ID missing')
    form = urllib.parse.urlencode({
        'grant_type': 'refresh_token',
        'refresh_token': state['refresh_token'],
        'client_id': CLIENT_ID,
    }).encode('ascii')
    result = request('https://api.x.com/2/oauth2/token', method='POST', data=form,
                     headers={'Content-Type': 'application/x-www-form-urlencoded'})
    if not result.get('access_token'):
        raise RuntimeError('Token refresh returned no access_token')
    if result.get('refresh_token'):
        state['refresh_token'] = result['refresh_token']
    return result['access_token']


def items_from_feed():
    data = request(FEED)
    root = ET.fromstring(data)
    if root.tag != 'rss': raise RuntimeError('Not RSS XML')
    items = []
    for item in root.findall('./channel/item'):
        title = (item.findtext('title') or '').strip()
        link = (item.findtext('link') or '').strip()
        guid = (item.findtext('guid') or link).strip()
        if title and link.startswith('https://stat.fi/fi/julkaisu/') and guid:
            items.append({'id': guid, 'title': title, 'link': link})
    if not items: raise RuntimeError('RSS empty or missing valid publications; refusing state update')
    return items


def make_text(item):
    # Bare domain: test showed X may still create a clickable card; billing not guaranteed.
    link = item['link'].removeprefix('https://')
    suffix = '\n\n' + link
    title = item['title']
    if len(title) + len(suffix) > 270:
        title = title[:270-len(suffix)-1].rstrip() + '…'
    return title + suffix


def main():
    if MODE not in ('dry_run', 'live'):
        raise RuntimeError('MODE must be dry_run or live')
    if not KEY: raise RuntimeError('X_STATE_KEY missing')
    cipher = Fernet(KEY.encode('ascii'))
    state = load_state(cipher)
    feed = items_from_feed()
    if not state['initialized']:
        # First run records the entire current feed, NEVER publishes historical items.
        state['seen'] = list(dict.fromkeys(x['id'] for x in feed))
        state['initialized'] = True
        save_state(cipher, state, 'Initialize X publisher baseline')
        print(f'Baseline initialized: {len(state["seen"])} items; no posts made.')
        return
    seen = set(state['seen'])
    new = [x for x in reversed(feed) if x['id'] not in seen]
    print(f'New RSS items: {len(new)}; mode={MODE}')
    if MODE == 'dry_run':
        for item in new[:MAX_POSTS]: print('PREVIEW:', make_text(item))
        return
    if not EXPECTED_USER: raise RuntimeError('X_EXPECTED_USERNAME required in live mode')
    if len(new) > MAX_POSTS:
        raise RuntimeError(f'{len(new)} new items exceeds MAX_POSTS={MAX_POSTS}; stopping to prevent bulk posting')
    if not new: return
    access = refresh_token(state)
    # Persist rotated refresh token BEFORE posting, so later runs can refresh.
    save_state(cipher, state, 'Rotate X OAuth refresh token')
    user = request('https://api.x.com/2/users/me', headers={'Authorization': 'Bearer '+access})
    actual = str(user.get('data', {}).get('username', '')).lower()
    if actual != EXPECTED_USER:
        raise RuntimeError(f'Wrong X account @{actual}; expected @{EXPECTED_USER}')
    for item in new:
        text = make_text(item)
        result = request('https://api.x.com/2/tweets', method='POST',
                         data=json.dumps({'text': text}, ensure_ascii=False).encode('utf-8'),
                         headers={'Authorization': 'Bearer '+access, 'Content-Type': 'application/json'})
        if not result.get('data', {}).get('id'):
            raise RuntimeError('X did not confirm post; stopping')
        state['seen'].append(item['id'])
        # Save immediately after each success to reduce duplicate risk on retry.
        save_state(cipher, state, 'Record published X item')
        print('Posted X item:', item['id'])


if __name__ == '__main__':
    try: main()
    except Exception as exc:
        print('ERROR:', str(exc), file=sys.stderr)
        sys.exit(1)
