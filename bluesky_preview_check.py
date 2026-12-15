#!/usr/bin/env python3
"""Read-only Open Graph image check for a Statistics Finland release."""
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

PUBLICATION = 'https://stat.fi/fi/julkaisu/cmq50v9bzezyx06vsni83k54r'
ALLOWED_IMAGE_HOSTS = {'stat.fi', 'www.stat.fi', 'tkcdn.azureedge.net'}
MAX_IMAGE_BYTES = 950_000


class OpenGraphParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = {}

    def handle_starttag(self, tag, attrs):
        if tag != 'meta':
            return
        attributes = dict(attrs)
        name = (attributes.get('property') or attributes.get('name') or '').lower()
        if name in ('og:title', 'og:description', 'og:image', 'twitter:image'):
            self.tags.setdefault(name, attributes.get('content', '').strip())


def allowed_image_host(host):
    return host in ALLOWED_IMAGE_HOSTS or bool(host and host.endswith('.stat.fi'))


def get(url, max_bytes):
    request = Request(url, headers={'User-Agent': 'StatisticsFinland-PreviewCheck/1.1'})
    with urlopen(request, timeout=20) as response:
        data = response.read(max_bytes + 1)
        return response.status, response.geturl(), response.headers.get_content_type(), data


def main():
    print('Testing publication:', PUBLICATION)
    status, final_url, _, html = get(PUBLICATION, 1_000_000)
    print('Publication HTTP status:', status)
    print('Publication final host:', urlparse(final_url).hostname)
    if urlparse(final_url).hostname != 'stat.fi':
        raise RuntimeError('Unexpected publication redirect')
    if len(html) > 1_000_000:
        raise RuntimeError('Publication HTML exceeds 1 MB')

    parser = OpenGraphParser()
    parser.feed(html.decode('utf-8', errors='replace'))
    print('og:title present:', bool(parser.tags.get('og:title')))
    print('og:description present:', bool(parser.tags.get('og:description')))
    image = parser.tags.get('og:image') or parser.tags.get('twitter:image')
    print('og:image or twitter:image present:', bool(image))
    if not image:
        print('No preview image was declared.')
        return

    image_url = urljoin(PUBLICATION, image)
    parsed = urlparse(image_url)
    print('Image host:', parsed.hostname)
    print('Image path:', parsed.path)
    print('Image scheme:', parsed.scheme)
    print('Accepted by current publisher rule:', allowed_image_host(parsed.hostname))
    if parsed.scheme != 'https' or not allowed_image_host(parsed.hostname):
        print('Image fetch skipped: untrusted URL')
        return

    image_status, image_final_url, mime, image_bytes = get(image_url, MAX_IMAGE_BYTES)
    final_host = urlparse(image_final_url).hostname
    print('Image HTTP status:', image_status)
    print('Final image host:', final_host)
    if not allowed_image_host(final_host):
        raise RuntimeError('Unexpected image redirect')
    print('MIME type:', mime)
    print('Image bytes read:', len(image_bytes))
    print('Under 950 KB:', 0 < len(image_bytes) <= MAX_IMAGE_BYTES)
    print('Supported image format:', mime in ('image/png', 'image/jpeg', 'image/webp'))
    print('No Bluesky post or blob upload was attempted.')


if __name__ == '__main__':
    try:
        main()
    except (HTTPError, URLError, RuntimeError) as exc:
        print('Image diagnostic failed:', type(exc).__name__, str(exc))
        raise
