"""Check local JS/CSS references in MFE image HTML; never accept HTML as a JS file."""
import re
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


def verify_authn(folder):
    """Check the Ulmo layout in shipped CSS, ignoring comments and source maps."""
    css = '\n'.join(path.read_text(encoding='utf-8') for path in folder.rglob('*.css'))
    css = re.sub(r'/\*.*?\*/', '', css, flags=re.S)
    if not re.search(r'--fpt-auth-brand\s*:\s*#071[aA]33\s*[;}]', css):
        raise ValueError('authn: missing navy --fpt-auth-brand declaration')
    if not re.search(r'\.fpt-auth-visual(?=[,\s{])[^{}]*\{[^{}]*background(?:-color)?\s*:\s*'
                     r'var\(\s*--fpt-auth-brand\s*\)', css):
        raise ValueError('authn: missing branded .fpt-auth-visual background')
    if not re.search(r'\.fpt-sso-provider(?=[,\s{])[^{}]*\{', css):
        raise ValueError('authn: missing SSO provider styles')
    remaining = {'FPT Polytechnic', 'fpt-polytechnic-logo-white.png'}
    for path in folder.rglob('*.js'):
        data = path.read_bytes()
        remaining = {value for value in remaining if value.encode() not in data}
        if not remaining:
            break
    if remaining:
        raise ValueError(f'authn: missing branding in JS: {sorted(remaining)}')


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
    if app == 'authn':
        verify_authn(folder)
    print(f'{app}: local entrypoint assets PASS')


if __name__ == '__main__':
    if len(sys.argv) < 3:
        raise SystemExit('Usage: fpt-verify-mfe-assets.py DIST_ROOT APP [APP...]')
    for name in sys.argv[2:]:
        verify(Path(sys.argv[1]), name)
