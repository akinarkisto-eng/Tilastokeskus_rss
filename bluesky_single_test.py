#!/usr/bin/env python3
"""One-off Bluesky publishing test, separate from the production RSS publisher."""
import datetime as dt
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

MARKER = Path('.github/bluesky-single-test-attempt.json')
HANDLE = os.environ.get('BLUESKY_HANDLE', '').strip().lstrip('@').lower()
PASSWORD = os.environ.get('BLUESKY_APP_PASSWORD', '')
MODE = os.environ.get('MODE', 'dry_run')
CONFIRM = os.environ.get('CONFIRM', '')
TITLE = 'TESTI: Tilastokeskuksen Bluesky-julkaisuautomaation kokeilu'
LINK = 'https://stat.fi/fi/'
TEXT = TITLE + '\n\n' + LINK


def api(path, body, token=None):
    headers = {'Content-Type': 'application/json', 'User-Agent': 'StatisticsFinland-BlueskyTest/1.0'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request('https://bsky.social/xrpc/' + path,
                                 data=json.dumps(body).encode('utf-8'),
                                 headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'Bluesky API HTTP {exc.code} at {path}') from None


def save_marker():
    MARKER.parent.mkdir(parents=True, exist_ok=True)
    MARKER.write_text(json.dumps({'test': 'bluesky-single-2026-12', 'status': 'attempted'}, indent=2) + '\n')
    subprocess.run(['git', 'add', str(MARKER)], check=True)
    subprocess.run(['git', 'commit', '-m', 'Reserve one-off Bluesky publication test'], check=True)
    subprocess.run(['git', 'push', 'origin', 'HEAD:main'], check=True)


def main():
    if MODE not in ('dry_run', 'live'):
        raise RuntimeError('Invalid mode')
    if MARKER.exists():
        raise RuntimeError('One-off test already reserved; do not repeat automatically')
    start = len((TITLE + '\n\n').encode('utf-8'))
    end = start + len(LINK.encode('utf-8'))
    record = {
        '$type': 'app.bsky.feed.post',
        'text': TEXT,
        'createdAt': dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
        'facets': [{'index': {'byteStart': start, 'byteEnd': end},
                    'features': [{'$type': 'app.bsky.richtext.facet#link', 'uri': LINK}]}],
    }
    print('Mode:', MODE)
    print('Post preview:\n' + TEXT)
    if MODE == 'dry_run':
        print('No Bluesky post made.')
        return
    if CONFIRM != 'JULKAISE TESTI':
        raise RuntimeError('Live mode requires exact confirmation: JULKAISE TESTI')
    if HANDLE != 'stat.fi' or not PASSWORD:
        raise RuntimeError('Expected @stat.fi credentials missing')
    session = api('com.atproto.server.createSession', {'identifier': HANDLE, 'password': PASSWORD})
    if str(session.get('handle', '')).lower() != HANDLE or not session.get('did'):
        raise RuntimeError('Authenticated Bluesky account does not match @stat.fi')
    save_marker()  # Fail closed before the irreversible API call.
    result = api('com.atproto.repo.createRecord',
                 {'repo': session['did'], 'collection': 'app.bsky.feed.post', 'record': record},
                 session['accessJwt'])
    if not result.get('uri'):
        raise RuntimeError('Bluesky did not confirm publication; test remains reserved')
    print('One test post published to @stat.fi.')
    print('Record URI:', result['uri'])
    print('The test is reserved against accidental repetition.')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('ERROR:', exc, file=sys.stderr)
        sys.exit(1)
