"""Exercise the MFE image entrypoint verification without a Docker daemon."""
import importlib.util
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location('asset_guard', Path(__file__).with_name('fpt-verify-mfe-assets.py'))
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


class TestMfeAssetGuard(unittest.TestCase):
    """Reject common blank-screen packaging mistakes."""
    def test_asset_contract(self):
        """Check valid image, missing chunk, wrong MIME content and wrong app path."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            app = root / 'learning'
            app.mkdir()
            html = app / 'index.html'
            html.write_text('<script src="/learning/app.js"></script><link rel="stylesheet" href="style.css">')
            js = app / 'app.js'
            js.write_text('console.log("ready")')
            (app / 'style.css').write_text('body { color: black; }')
            MODULE.verify(root, 'learning')
            js.unlink()
            with self.assertRaises(ValueError):
                MODULE.verify(root, 'learning')
            js.write_text('<!DOCTYPE html><html></html>')
            with self.assertRaises(ValueError):
                MODULE.verify(root, 'learning')
            html.write_text('<script src="/other/app.js"></script>')
            with self.assertRaises(ValueError):
                MODULE.verify(root, 'learning')

    def test_compiled_authn(self):
        """Check the source contract and reject missing or stale production CSS."""
        patch = Path(__file__).resolve().parents[1] / 'fpt_indigo_ui/patches/authn.patch'
        styles = patch.read_text().split('scss += String.raw`', 1)[1].split('`;', 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            js = folder / 'app.js'
            js.write_text('FPT Polytechnic fpt-polytechnic-logo-white.png')
            css = folder / 'app.css'
            css.write_text(styles)
            MODULE.verify_authn(folder)
            compact = (':root{--fpt-auth-brand:#071a33}.fpt-auth-panel,.fpt-auth-visual{'
                       'background:var(--fpt-auth-brand)!important}.fpt-sso-provider{display:flex}')
            css.write_text(compact)
            MODULE.verify_authn(folder)
            (folder / 'app.css.map').write_text(compact)
            for broken in ('', '/*' + compact + '*/', compact.replace('#071a33', '#ffffff'),
                           compact.replace('var(--fpt-auth-brand)', 'none'),
                           compact.replace('.fpt-auth-visual', '.fpt-auth-wedge'),
                           compact.replace('.fpt-sso-provider', '.other')):
                css.write_text(broken)
                with self.assertRaises(ValueError):
                    MODULE.verify_authn(folder)
            css.write_text(compact)
            js.write_text('FPT Polytechnic')
            with self.assertRaises(ValueError):
                MODULE.verify_authn(folder)
