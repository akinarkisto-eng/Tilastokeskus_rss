#!/usr/bin/env python3
"""Read-only verification of a Statistics Finland publication in X's user timeline.

Never posts, refreshes OAuth tokens, or modifies GitHub state.
A positive match requires an exact publication URL in an X URL entity.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

USER_ID = '253837902'
BASE = 'https://stat.fi/fi/julkaisu/'
DEFAULT_ID = 'cmf5hmjn53tqo07upczrt6w5z'
MAX_PAGES = 5


def target_url(value):
    value = value.strip().rstrip('/')
    if value.startswith(BASE):
        value = value[len(BASE):]
    if not value or not all(ch.isascii() and ch.isalnum() for ch in value):
        raise ValueError('Invalid publication ID or URL')
    return BASE + value


def canonical_url(value):
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme != 'https' or parsed.hostname not in ('stat.fi', 'www.stat.fi'):
        return None
    return 'https://stat.fi' + parsed.path.rstrip('/')


def exact_matches(page, target):
    matches = []
    for post in page.get('data', []):
        urls = post.get('entities', {}).get('urls', [])
        if any(canonical_url(u.get(key, '')) == target
               for u in urls for key in ('expanded_url', 'unwound_url', 'url')):
            matches.append({'id': str(post['id']), 'created_at': post.get('created_at', '')})
    return matches


def fetch_page(token, next_token=None):
    params = {'max_results': '100', 'tweet.fields': 'created_at,entities'}
    if next_token:
        params['pagination_token'] = next_token
    url = f'https://api.x.com/2/users/{USER_ID}/tweets?' + urllib.parse.urlencode(params)
    request = urllib.request.Request(url, headers={
        'Authorization': 'Bearer ' + token,
        'User-Agent': 'StatisticsFinland-X-ReadOnly-Verification/1.0',
        'Accept': 'application/json',
    })
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f'X API returned HTTP {exc.code}; verification inconclusive') from None


def verify(token, target, max_pages=MAX_PAGES):
    matches = []
    next_token = None
    pages = 0
    exhausted = False
    for _ in range(max_pages):
        page = fetch_page(token, next_token)
        if not isinstance(page.get('data', []), list):
            raise RuntimeError('Unexpected X API response')
        pages += 1
        matches.extend(exact_matches(page, target))
        next_token = page.get('meta', {}).get('next_token')
        if not next_token:
            exhausted = True
            break
    return matches, pages, exhausted


def main():
    token = os.environ.get('X_READ_BEARER_TOKEN', '').strip()
    if not token:
        raise RuntimeError('Missing X_READ_BEARER_TOKEN secret (X developer app bearer token)')
    target = target_url(os.environ.get('PUBLICATION_ID', DEFAULT_ID))
    matches, pages, exhausted = verify(token, target)
    print('Publication:', target)
    print('Timeline pages checked:', pages)
    if matches:
        print('CONFIRMED: exact publication URL found in X URL entities.')
        for match in matches:
            print(f"X post: https://x.com/tilastokeskus/status/{match['id']} ({match['created_at']})")
    else:
        print('INCONCLUSIVE: no exact match in inspected timeline pages.')
        print('Timeline pagination exhausted:', exhausted)
        print('Absence is NOT proof the post was never published.')
    print('Read-only: no X posts, OAuth refreshes or GitHub state changes.')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print('ERROR:', exc, file=sys.stderr)
        sys.exit(1)
