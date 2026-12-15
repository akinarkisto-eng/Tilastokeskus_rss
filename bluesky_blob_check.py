#!/usr/bin/env python3
"""Upload a public Statistics Finland preview image as a Bluesky blob, without posting."""
import json
import os
import sys
import urllib.error
import urllib.request

IMAGE_URL = 'https://tkcdn.azureedge.net/images_verkko/social_share_fi.png'
EXPECTED_HANDLE = 'stat.fi'
MAX_BYTES = 950_000


def send(url, data, content_type, token=None):
    headers = {'Content-Type': content_type, 'User-Agent': 'StatisticsFinland-BlueskyBlobCheck/1.0'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    request = urllib.request.Request(url, data=data, headers=headers, method='POST')
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def main():
    handle = os.environ.get('BLUESKY_HANDLE', '').strip().lstrip('@').lower()
    password = os.environ.get('BLUESKY_APP_PASSWORD', '')
    if handle != EXPECTED_HANDLE or not password:
        raise RuntimeError('Expected @stat.fi credentials missing')

    image_request = urllib.request.Request(IMAGE_URL, headers={'User-Agent': 'StatisticsFinland-BlueskyBlobCheck/1.0'})
    with urllib.request.urlopen(image_request, timeout=20) as response:
        if response.geturl() != IMAGE_URL:
            raise RuntimeError('Unexpected image redirect')
        mime = response.headers.get_content_type()
        image = response.read(MAX_BYTES + 1)
    if mime != 'image/png' or not image or len(image) > MAX_BYTES:
        raise RuntimeError('Unexpected image type or size')
    print('Image downloaded:', len(image), 'bytes; MIME:', mime)

    session = send('https://bsky.social/xrpc/com.atproto.server.createSession',
                   json.dumps({'identifier': handle, 'password': password}).encode('utf-8'),
                   'application/json')
    if session.get('handle', '').lower() != EXPECTED_HANDLE or not session.get('did'):
        raise RuntimeError('Authenticated Bluesky account mismatch')
    print('Bluesky authentication verified for @stat.fi')

    result = send('https://bsky.social/xrpc/com.atproto.repo.uploadBlob',
                  image, mime, session['accessJwt'])
    blob = result.get('blob', {})
    if not blob.get('ref') or blob.get('mimeType') != 'image/png':
        raise RuntimeError('Bluesky did not return a valid PNG blob')
    print('Bluesky uploadBlob succeeded.')
    print('Blob MIME:', blob.get('mimeType'))
    print('Blob size:', blob.get('size'))
    print('No Bluesky post was created. No GitHub publication history was modified.')


if __name__ == '__main__':
    try:
        main()
    except urllib.error.HTTPError as error:
        print('Bluesky HTTP error:', error.code, file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print('ERROR:', type(error).__name__, str(error), file=sys.stderr)
        sys.exit(1)
