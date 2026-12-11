#!/usr/bin/env python3
"""Independent Bluesky RSS publisher. Starts in dry_run; no X code changed."""
import datetime as dt
import json
import os
import subprocess
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

FEED = 'https://akinarkisto-eng.github.io/Tilastokeskus_rss/tiedotteet.xml'
API = 'https://api.stat.fi/content/publications'
STATE = Path('.github/bluesky-publisher-state.json')
CUTOFF = dt.datetime(2026, 12, 14, 6, tzinfo=dt.timezone.utc)
MODE = os.environ.get('MODE', 'dry_run')
HANDLE = os.environ.get('BLUESKY_HANDLE', '').lstrip('@').lower()
PASSWORD = os.environ.get('BLUESKY_APP_PASSWORD', '')
MAX_POSTS = 15


def http(url, payload=None, token=None):
    headers = {'User-Agent': 'StatisticsFinland-BlueskyPublisher/1.0'}
    if payload is not None:
        headers['Content-Type'] = 'application/json'
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8') if payload is not None else None, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as response:
        data = response.read()
    return json.loads(data) if payload is not None or url.startswith(API) else data


def save(state, message):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    subprocess.run(['git', 'add', str(STATE)], check=True)
    if subprocess.run(['git', 'diff', '--cached', '--quiet']).returncode:
        subprocess.run(['git', 'commit', '-m', message], check=True)
        subprocess.run(['git', 'push', 'origin', 'HEAD:main'], check=True)


def feed_items():
    root = ET.fromstring(http(FEED))
    if root.tag != 'rss':
        raise RuntimeError('Not an RSS document')
    result = []
    for entry in root.findall('./channel/item'):
        title = (entry.findtext('title') or '').strip()
        link = (entry.findtext('link') or '').strip()
        guid = (entry.findtext('guid') or link).strip()
        if title and guid and link.startswith('https://stat.fi/fi/julkaisu/'):
            result.append({'id': guid, 'title': title, 'link': link})
    if not result:
        raise RuntimeError('No RSS items; refusing to update state')
    return result


def release_dates():
    dates = {}
    offset = 0
    for _ in range(20):
        q = urllib.parse.urlencode({'endDate': '*', 'startDate': '*', 'statistic': 'all',
                                    'topic': 'all', 'pubType': 'all', 'published': 'true',
                                    'start': offset, 'rows': 100, 'lang': 'fi',
                                    'sort': 'desc', 'showTotal': 'true'})
        response = http(API + '?' + q)
        page = response.get('publications', [])
        if not isinstance(page, list):
            raise RuntimeError('Unexpected API response')
        for entry in page:
            if entry.get('id') and entry.get('plannedReleaseDate'):
                dates[entry['id']] = entry['plannedReleaseDate']
        offset += len(page)
        if not page or offset >= int(response.get('count', offset)):
            break
    return dates


def eligible(item, dates):
    key = item['link'].rsplit('/', 1)[-1]
    if key not in dates:
        raise RuntimeError('Missing release date for ' + key)
    date = dt.datetime.fromisoformat(dates[key].replace('Z', '+00:00'))
    if date.tzinfo is None:
        raise RuntimeError('Release date lacks timezone')
    return date >= CUTOFF


def make_post(item):
    link = item['link']
    suffix = '\n\n' + link
    title = item['title']
    # Bluesky limit is 300 graphemes; use conservative character cap.
    if len(title) + len(suffix) > 275:
        title = title[:max(0, 274 - len(suffix))].rstrip() + '…'
    text = title + suffix
    start = len((title + '\n\n').encode('utf-8'))
    end = start + len(link.encode('utf-8'))
    return {'$type': 'app.bsky.feed.post', 'text': text,
            'createdAt': dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
            'facets': [{'index': {'byteStart': start, 'byteEnd': end},
                        'features': [{'$type': 'app.bsky.richtext.facet#link', 'uri': link}]}]}


def main():
    if MODE not in ('dry_run', 'live'):
        raise RuntimeError('Invalid MODE')
    items = feed_items()
    dates = release_dates()
    eligible_items = [item for item in items if eligible(item, dates)]
    if not STATE.exists():
        state = {'initialized': True, 'seen': [i['id'] for i in items], 'queue': [], 'pending': None}
        save(state, 'Initialize Bluesky publisher baseline')
        print('Bluesky baseline initialized; no posts made')
        return
    state = json.loads(STATE.read_text(encoding='utf-8'))
    if not state.get('initialized') or state.get('pending'):
        raise RuntimeError('Uninitialized or unresolved publishing state; manual review required')
    seen = set(state['seen'])
    queue = state.setdefault('queue', [])
    queued = {i['id'] for i in queue}
    for item in reversed(eligible_items):
        if item['id'] not in seen and item['id'] not in queued:
            queue.append(item)
            queued.add(item['id'])
    print(f'Bluesky queued: {len(queue)}; this run: {min(MAX_POSTS,len(queue))}; mode={MODE}')
    if MODE == 'dry_run':
        for item in queue[:MAX_POSTS]:
            print('PREVIEW:', make_post(item)['text'])
        return
    if dt.datetime.now(dt.timezone.utc) < CUTOFF:
        raise RuntimeError('Live publishing blocked before 14 Dec 2026 08:00 Helsinki')
    if not HANDLE or not PASSWORD:
        raise RuntimeError('Missing Bluesky credentials')
    if queue:
        save(state, 'Queue Bluesky RSS items')
    if not queue:
        return
    session = http('https://bsky.social/xrpc/com.atproto.server.createSession',
                   {'identifier': HANDLE, 'password': PASSWORD})
    if session.get('handle', '').lower() != HANDLE:
        raise RuntimeError('Bluesky account mismatch')
    for item in list(queue[:MAX_POSTS]):
        state['pending'] = {'id': item['id']}
        save(state, 'Mark Bluesky item as publishing')
        result = http('https://bsky.social/xrpc/com.atproto.repo.createRecord',
                      {'repo': session['did'], 'collection': 'app.bsky.feed.post',
                       'record': make_post(item)}, session['accessJwt'])
        if not result.get('uri'):
            raise RuntimeError('Bluesky did not confirm post; pending retained')
        state['seen'].append(item['id'])
        state['queue'] = [x for x in state['queue'] if x['id'] != item['id']]
        state['pending'] = None
        save(state, 'Record published Bluesky item')
        print('Published:', item['id'])


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('ERROR:', error, file=sys.stderr)
        sys.exit(1)
