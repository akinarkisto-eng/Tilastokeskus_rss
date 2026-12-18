#!/usr/bin/env python3
"""Bluesky RSS publisher: durable queue, preview cards, safe concurrent Git writes."""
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
from html.parser import HTMLParser
from pathlib import Path

FEED = 'https://akinarkisto-eng.github.io/Tilastokeskus_rss/tiedotteet.xml'
API = 'https://api.stat.fi/content/publications'
STATE = Path('.github/bluesky-publisher-state.json')
CUTOFF = dt.datetime(2026, 12, 14, 6, tzinfo=dt.timezone.utc)
MODE = os.environ.get('MODE', 'dry_run')
HANDLE = os.environ.get('BLUESKY_HANDLE', '').strip().lstrip('@').lower()
PASSWORD = os.environ.get('BLUESKY_APP_PASSWORD', '')
MAX_POSTS = 15


def git(*args, check=True):
    return subprocess.run(['git', *args], check=check, capture_output=True, text=True)


def save(state, message):
    """Retry a state-only commit atop latest main; never force push or replay X posts."""
    for attempt in range(1, 7):
        # Only the state file is ours. Other workflows may commit at any moment.
        git('fetch', 'origin', 'main')
        git('reset', '--hard', 'origin/main')
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        git('add', '--', str(STATE))
        if git('diff', '--cached', '--quiet', check=False).returncode == 0:
            return
        git('commit', '-m', message)
        push = git('push', 'origin', 'HEAD:main', check=False)
        if push.returncode == 0:
            return
        if attempt == 6:
            raise RuntimeError('GitHub state push rejected after six attempts; no new post will be sent')
        print(f'GitHub branch changed during save; retry {attempt}/6')
        time.sleep(attempt)


def http(url, payload=None, token=None):
    headers = {'User-Agent': 'StatisticsFinland-BlueskyPublisher/1.3'}
    if payload is not None:
        headers['Content-Type'] = 'application/json'
    if token:
        headers['Authorization'] = 'Bearer ' + token
    req = urllib.request.Request(url, data=json.dumps(payload).encode('utf-8') if payload is not None else None, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as response:
        raw = response.read()
    return json.loads(raw) if payload is not None or url.startswith(API) else raw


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
        raise RuntimeError('No RSS items; state unchanged')
    return result


def release_dates():
    dates, offset = {}, 0
    for _ in range(20):
        query = urllib.parse.urlencode({
            'endDate': '*', 'startDate': '*', 'statistic': 'all', 'topic': 'all',
            'pubType': 'all', 'published': 'true', 'start': offset, 'rows': 100,
            'lang': 'fi', 'sort': 'desc', 'showTotal': 'true'})
        data = http(API + '?' + query)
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


def eligible(item, dates):
    ident = item['link'].rsplit('/', 1)[-1]
    if ident not in dates:
        raise RuntimeError('Missing release date for ' + ident)
    when = dt.datetime.fromisoformat(dates[ident].replace('Z', '+00:00'))
    if when.tzinfo is None:
        raise RuntimeError('Release date lacks timezone')
    return when >= CUTOFF


class MetaParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = {}

    def handle_starttag(self, tag, attrs):
        if tag != 'meta':
            return
        fields = dict(attrs)
        name = (fields.get('property') or fields.get('name') or '').lower()
        if name in ('og:title', 'og:description', 'og:image', 'twitter:image'):
            self.values.setdefault(name, fields.get('content', '').strip())


def trusted_host(host):
    return host == 'stat.fi' or bool(host and host.endswith('.stat.fi')) or host == 'tkcdn.azureedge.net'


def fetch_metadata(link):
    parsed = urllib.parse.urlparse(link)
    if parsed.scheme != 'https' or parsed.hostname != 'stat.fi' or not parsed.path.startswith('/fi/julkaisu/'):
        raise ValueError('Untrusted publication URL')
    req = urllib.request.Request(link, headers={'User-Agent': 'StatisticsFinland-BlueskyPublisher/1.3'})
    with urllib.request.urlopen(req, timeout=20) as response:
        final = urllib.parse.urlparse(response.geturl())
        if final.scheme != 'https' or not trusted_host(final.hostname):
            raise ValueError('Unexpected publication redirect')
        raw = response.read(1_000_001)
    if len(raw) > 1_000_000:
        raise ValueError('Publication HTML exceeds 1 MB')
    parser = MetaParser()
    parser.feed(raw.decode('utf-8', errors='replace'))
    return parser.values


def upload_thumbnail(image_url, token):
    parsed = urllib.parse.urlparse(image_url)
    if parsed.scheme != 'https' or not trusted_host(parsed.hostname):
        raise ValueError('Untrusted image URL host: ' + str(parsed.hostname))
    req = urllib.request.Request(image_url, headers={'User-Agent': 'StatisticsFinland-BlueskyPublisher/1.3'})
    with urllib.request.urlopen(req, timeout=20) as response:
        final = urllib.parse.urlparse(response.geturl())
        if final.scheme != 'https' or not trusted_host(final.hostname):
            raise ValueError('Untrusted image redirect host: ' + str(final.hostname))
        mime = response.headers.get_content_type()
        if mime not in ('image/jpeg', 'image/png', 'image/webp'):
            raise ValueError('Unsupported image MIME type: ' + mime)
        image = response.read(950_001)
    if not image or len(image) > 950_000:
        raise ValueError('Image missing or larger than 950 KB')
    req = urllib.request.Request('https://bsky.social/xrpc/com.atproto.repo.uploadBlob',
                                 data=image, headers={'Authorization': 'Bearer ' + token, 'Content-Type': mime}, method='POST')
    with urllib.request.urlopen(req, timeout=30) as response:
        blob = json.load(response).get('blob')
    if not blob:
        raise RuntimeError('Bluesky uploadBlob response lacks blob')
    return blob


def make_post(item):
    link, title = item['link'], item['title']
    suffix = '\n\n' + link
    if len(title) + len(suffix) > 275:
        title = title[:max(0, 274 - len(suffix))].rstrip() + '…'
    start = len((title + '\n\n').encode('utf-8'))
    return {'$type': 'app.bsky.feed.post', 'text': title + suffix,
            'createdAt': dt.datetime.now(dt.timezone.utc).isoformat().replace('+00:00', 'Z'),
            'facets': [{'index': {'byteStart': start, 'byteEnd': start + len(link.encode('utf-8'))},
                        'features': [{'$type': 'app.bsky.richtext.facet#link', 'uri': link}]}]}


def add_external_card(record, item, token):
    metadata = fetch_metadata(item['link'])
    external = {'uri': item['link'], 'title': metadata.get('og:title') or item['title'],
                'description': metadata.get('og:description') or ''}
    image_url = metadata.get('og:image') or metadata.get('twitter:image')
    if image_url:
        image_url = urllib.parse.urljoin(item['link'], image_url)
        try:
            external['thumb'] = upload_thumbnail(image_url, token)
        except (ValueError, urllib.error.URLError, RuntimeError) as error:
            print('WARNING: preview thumbnail unavailable:', type(error).__name__, str(error))
    else:
        print('WARNING: no og:image or twitter:image in publication metadata')
    record['embed'] = {'$type': 'app.bsky.embed.external', 'external': external}


def main():
    if MODE not in ('dry_run', 'live'):
        raise RuntimeError('Invalid MODE')
    # Refuse to silently reinitialize if state file is absent.
    if not STATE.exists():
        raise RuntimeError('Bluesky history missing; do not initialize over a live account')
    state = json.loads(STATE.read_text(encoding='utf-8'))
    if not state.get('initialized') or state.get('pending'):
        raise RuntimeError('Uninitialized or unresolved publishing state; manual review required')
    items = feed_items()
    dates = release_dates()
    current = [item for item in items if eligible(item, dates)]
    seen = set(state['seen'])
    queue = state.setdefault('queue', [])
    queued = {i['id'] for i in queue}
    for item in reversed(current):
        if item['id'] not in seen and item['id'] not in queued:
            queue.append(item)
            queued.add(item['id'])
    print(f'Bluesky queued: {len(queue)}; this run: {min(MAX_POSTS, len(queue))}; mode={MODE}', flush=True)
    if MODE == 'dry_run':
        for item in queue[:MAX_POSTS]:
            print('PREVIEW:', make_post(item)['text'])
        return
    if dt.datetime.now(dt.timezone.utc) < CUTOFF:
        raise RuntimeError('Live publishing blocked before cutover')
    if not HANDLE or not PASSWORD:
        raise RuntimeError('Missing Bluesky credentials')
    if not queue:
        return
    # Persist the queue before any irreversible publication.
    save(state, 'Queue Bluesky RSS items')
    session = http('https://bsky.social/xrpc/com.atproto.server.createSession',
                   {'identifier': HANDLE, 'password': PASSWORD})
    if session.get('handle', '').lower() != HANDLE:
        raise RuntimeError('Bluesky account mismatch')
    for item in list(queue[:MAX_POSTS]):
        record = make_post(item)
        try:
            add_external_card(record, item, session['accessJwt'])
        except (ValueError, urllib.error.URLError, RuntimeError) as error:
            print('WARNING: metadata unavailable:', type(error).__name__, str(error))
            record['embed'] = {'$type': 'app.bsky.embed.external',
                               'external': {'uri': item['link'], 'title': item['title'], 'description': ''}}
        state['pending'] = {'id': item['id']}
        save(state, 'Mark Bluesky item as publishing')
        result = http('https://bsky.social/xrpc/com.atproto.repo.createRecord',
                      {'repo': session['did'], 'collection': 'app.bsky.feed.post', 'record': record},
                      session['accessJwt'])
        if not result.get('uri'):
            raise RuntimeError('Bluesky did not confirm post; pending retained')
        state['seen'].append(item['id'])
        state['queue'] = [entry for entry in state['queue'] if entry['id'] != item['id']]
        state['pending'] = None
        save(state, 'Record published Bluesky item')
        print('Published:', item['id'], 'Preview image:', bool(record['embed']['external'].get('thumb')), flush=True)


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        print('ERROR:', str(error), file=sys.stderr)
        sys.exit(1)
