#!/usr/bin/env python3
"""Check Bluesky app-password authentication; never creates a post."""
import json
import os
import sys
import urllib.error
import urllib.request


def main():
    handle = os.environ.get('BLUESKY_HANDLE', '').strip().lstrip('@').lower()
    password = os.environ.get('BLUESKY_APP_PASSWORD', '')
    if not handle or not password:
        raise RuntimeError('BLUESKY_HANDLE or BLUESKY_APP_PASSWORD missing')
    payload = json.dumps({'identifier': handle, 'password': password}).encode('utf-8')
    req = urllib.request.Request(
        'https://bsky.social/xrpc/com.atproto.server.createSession',
        data=payload,
        headers={'Content-Type': 'application/json', 'User-Agent': 'StatisticsFinland-BlueskyAuthCheck/1.0'},
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            session = json.load(response)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f'Bluesky login failed: HTTP {error.code}') from None
    actual = str(session.get('handle', '')).lower()
    did = str(session.get('did', ''))
    if actual != handle or not did.startswith('did:'):
        raise RuntimeError('Bluesky account mismatch or DID missing')
    print('Bluesky login succeeded.')
    print('Authorized handle: @' + actual)
    print('DID present: True')
    print('No Bluesky posts were made.')


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('ERROR:', error, file=sys.stderr)
        sys.exit(1)
