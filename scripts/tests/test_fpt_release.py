"""Exercise branch and digest gates without contacting a registry or K8s."""
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


def script(name):
    path = Path(__file__).resolve().parents[1] / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = script('fpt-release')
k8s = script('fpt-k8s-images')
digest = 'sha256:' + '1' * 64
version = 'vw-1234567890-abcdef123456'
tags = {name: f'{release.HARBOR}/{name}:{version}' for name in release.IMAGES}
digests = {name: tag.split(':')[0] + '@' + digest for name, tag in tags.items()}


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        self.state = dict(profile='production', tags=tags, version=version,
                          ids={k: 'verified' for k in tags})

    def test_cross_environment(self):
        with patch.dict(os.environ, {'FPT_TEST_API': release.PROD['api']}):
            with self.assertRaises(SystemExit):
                release.hosts_for('server-test')
            self.assertEqual(release.hosts_for('production'), release.PROD)
        with self.assertRaises(SystemExit):
            release.publish(dict(self.state, profile='server-test'), None)

    def test_retagged_local_image_blocks_all_pushes(self):
        with patch.object(release, 'inspect', side_effect=[
                {'Id': 'verified'}] * 3 + [{'Id': 'different'}]), patch.object(release, 'run') as run:
            with self.assertRaises(SystemExit):
                release.publish(self.state, None)
            run.assert_not_called()

    def test_incomplete_publication_never_writes_release(self):
        with tempfile.TemporaryDirectory() as path, patch.object(release, 'inspect',
                return_value={'Id': 'verified', 'RepoDigests': list(digests.values())}), patch.object(
                    release, 'run', side_effect=['digest: ' + digest, '', 'push failed']):
            with self.assertRaises(SystemExit):
                release.publish(self.state, Path(path))
            self.assertFalse(list(Path(path).iterdir()))

    def test_verified_publication_and_workload_mapping(self):
        with tempfile.TemporaryDirectory() as path, patch.object(release, 'inspect',
                return_value={'Id': 'verified', 'RepoDigests': list(digests.values())}), patch.object(
                    release, 'run', return_value='digest: ' + digest):
            release.publish(self.state, Path(path))
            changes = k8s.targets(json.loads((Path(path) / (version + '.json')).read_text()))
            self.assertEqual(len(changes), 12)
            self.assertIn(('cms-worker', 'cms-worker', digests['openedx']), changes)
            self.assertIn(('ai-server-worker-analytics', 'worker-analytics', digests['ai-server-backend']), changes)

    def test_invalid_release(self):
        for data in [dict(profile='server-test', digests=digests), dict(profile='production', digests=tags),
                     dict(profile='production', digests={**digests, 'mfe': 'other/mfe@' + digest})]:
            with self.assertRaises(SystemExit):
                k8s.targets(data)

    def test_dry_run_rejects_wrong_cluster(self):
        with tempfile.TemporaryDirectory() as path, patch.object(k8s.subprocess, 'check_output',
                return_value='wrong-cluster') as cli:
            p = Path(path) / 'release.json'
            release.save(p, dict(self.state, digests=digests))
            with patch.object(sys, 'argv', ['cmd', str(p), '--context', 'expected']), self.assertRaises(SystemExit):
                k8s.main()
            self.assertEqual(cli.call_count, 1)

    def test_default_is_server_dry_run(self):
        containers = {d: c for pairs in k8s.TARGETS.values() for d, c in pairs.items()}

        def response(cmd, **kwargs):
            if cmd[1] == 'config':
                return 'cluster'
            if 'patch' in cmd:
                self.assertIn('--dry-run=server', cmd)
                return '{}'
            name = containers[cmd[6].split('/')[1]]
            spec = {'containers': [{'name': name, 'image': 'old'}]}
            return json.dumps({'metadata': {'uid': 'id'}, 'spec': {'template': {'spec': spec}}})

        with tempfile.TemporaryDirectory() as path, patch.object(k8s.subprocess, 'check_output',
                side_effect=response) as cli, patch.object(k8s.subprocess, 'run') as live:
            p = Path(path) / 'release.json'
            release.save(p, dict(self.state, digests=digests))
            with patch.object(sys, 'argv', ['cmd', str(p), '--context', 'cluster']):
                k8s.main()
            self.assertEqual(cli.call_count, 25)
            live.assert_not_called()


if __name__ == '__main__':
    unittest.main()
