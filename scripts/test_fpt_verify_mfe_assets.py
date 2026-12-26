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
