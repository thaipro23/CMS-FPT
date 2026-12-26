"""Check local JS/CSS references in MFE image HTML; never accept HTML as a JS file."""
import sys
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit


class AssetLinks(HTMLParser):
    """Collect executable script and stylesheet URLs."""
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'script' and values.get('src'):
            self.links.append(('js', values['src']))
        if tag == 'link' and 'stylesheet' in (values.get('rel') or '').split():
            self.links.append(('css', values.get('href') or ''))


def verify(root, app):
    """Require all local entry assets and at least one local executable script."""
    folder = (root / app).resolve()
    parser = AssetLinks()
    parser.feed((folder / 'index.html').read_text(encoding='utf-8'))
    scripts = 0
    for kind, url in parser.links:
        parts = urlsplit(url)
        if parts.scheme or parts.netloc:
            continue
        path = unquote(parts.path)
        if path.startswith('/' + app + '/'):
            path = path[len(app) + 2:]
        elif path.startswith('/'):
            raise ValueError(f'{app}: unexpected absolute asset path {url}')
        asset = (folder / path).resolve()
        if not path or not asset.is_relative_to(folder) or not asset.is_file() or asset.stat().st_size == 0:
            raise ValueError(f'{app}: missing/invalid {kind} asset {url}')
        with asset.open('rb') as source:
            prefix = source.read(1024).lstrip().lower()
        if prefix.startswith((b'<!doctype html', b'<html', b'<head', b'<body')):
            raise ValueError(f'{app}: HTML returned as {kind} asset {url}')
        scripts += kind == 'js'
    if not scripts:
        raise ValueError(f'{app}: no local script entrypoint')
    print(f'{app}: local entrypoint assets PASS')


if __name__ == '__main__':
    if len(sys.argv) < 3:
        raise SystemExit('Usage: fpt-verify-mfe-assets.py DIST_ROOT APP [APP...]')
    for name in sys.argv[2:]:
        verify(Path(sys.argv[1]), name)
