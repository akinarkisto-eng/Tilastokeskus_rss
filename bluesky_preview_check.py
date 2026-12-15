#!/usr/bin/env python3
"""Read-only preview-image diagnostics. Does not authenticate or post to Bluesky."""
import html.parser
import urllib.parse
import urllib.request
import urllib.error

PUBLICATION = 'https://stat.fi/fi/julkaisu/cmq50v9bzezyx06vsni83k54r'
ALLOWED = {'stat.fi', 'www.stat.fi'}

class Metadata(html.parser.HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags = {}
    def handle_starttag(self, tag, attrs):
        if tag != 'meta':
            return
        fields = dict(attrs)
        name = (fields.get('property') or fields.get('name') or '').lower()
        if name in ('og:image', 'twitter:image', 'og:title', 'og:description'):
            self.tags.setdefault(name, fields.get('content', ''))

def describe(url):
    parsed = urllib.parse.urlparse(url)
    print('Image host:', parsed.hostname)
    print('Image path:', parsed.path[:180])
    print('Image scheme:', parsed.scheme)
    print('Accepted by OLD host rule:', parsed.hostname in ALLOWED)
    print('Accepted by NEW stat.fi-subdomain rule:', parsed.hostname == 'stat.fi' or (parsed.hostname or '').endswith('.stat.fi'))
    if parsed.scheme != 'https':
        print('Image fetch skipped: not HTTPS')
        return
    # Metadata may refer to external CDNs. Diagnose only; never download arbitrary hosts.
    if not (parsed.hostname == 'stat.fi' or (parsed.hostname or '').endswith('.stat.fi')):
        print('Image fetch skipped: external image host requires explicit allowlisting')
        return
    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'StatisticsFinland-PreviewCheck/1.0'})
        with urllib.request.urlopen(req, timeout=20) as response:
            print('Final image host:', urllib.parse.urlparse(response.geturl()).hostname)
            print('MIME type:', response.headers.get_content_type())
            data = response.read(950001)
            print('Image bytes read:', len(data))
            print('Under 950 KB:', len(data) <= 950000)
    except (urllib.error.URLError, ValueError) as error:
        print('Image fetch error:', type(error).__name__, str(error))

def main():
    print('Testing publication:', PUBLICATION)
    try:
        req = urllib.request.Request(PUBLICATION, headers={'User-Agent': 'StatisticsFinland-PreviewCheck/1.0'})
        with urllib.request.urlopen(req, timeout=20) as response:
            page = response.read(1000001)
            print('Publication HTTP status:', response.status)
            print('Publication final host:', urllib.parse.urlparse(response.geturl()).hostname)
        if len(page) > 1000000:
            raise ValueError('HTML exceeded 1 MB')
        parser = Metadata()
        parser.feed(page.decode('utf-8', errors='replace'))
        print('og:title present:', bool(parser.tags.get('og:title')))
        print('og:description present:', bool(parser.tags.get('og:description')))
        image = parser.tags.get('og:image') or parser.tags.get('twitter:image')
        print('og:image or twitter:image present:', bool(image))
        if image:
            describe(urllib.parse.urljoin(PUBLICATION, image))
    except (urllib.error.URLError, ValueError) as error:
        print('ERROR:', type(error).__name__, str(error))
        raise
    print('No Bluesky post or blob upload was attempted.')

if __name__ == '__main__':
    main()
