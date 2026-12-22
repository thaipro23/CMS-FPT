"""Plan an image-only update on an already upgraded cluster. No schema changes."""
import argparse
import json
from pathlib import Path
import re
import subprocess

REGISTRY = 'harbor.poly.edu.vn/acms'
TARGETS = {
    'openedx': {n: n for n in ('lms', 'cms', 'lms-worker', 'cms-worker')},
    'mfe': {'mfe': 'mfe'},
    'ai-server-backend': {'ai-server-' + n: n for n in (
        'backend', 'worker', 'worker-bulk', 'worker-heavy', 'worker-analytics', 'beat')},
    'ai-server-frontend': {'ai-server-frontend': 'frontend'},
}


def targets(release):
    if release.get('profile') != 'production' or set(release.get('digests', {})) != set(TARGETS):
        raise SystemExit('Expected a complete production release from fpt-release.py publish')
    changes = []
    for name, deployments in TARGETS.items():
        image = release['digests'][name]
        if not re.fullmatch(re.escape(f'{REGISTRY}/{name}') + r'@sha256:[0-9a-f]{64}', image):
            raise SystemExit(f'Unexpected registry or digest for {name}')
        changes.extend((d, c, image) for d, c in deployments.items())
    return changes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('release', type=Path)
    parser.add_argument('--context', required=True)
    parser.add_argument('--namespace', default='openedx')
    parser.add_argument('--apply', action='store_true', help='Update images after all server dry runs')
    args = parser.parse_args()
    changes = targets(json.loads(args.release.read_text()))
    current = subprocess.check_output(['kubectl', 'config', 'current-context'], text=True).strip()
    if not current or current != args.context:
        raise SystemExit('Context mismatch. Check kubectl config current-context.')
    base = ['kubectl', '--context', current, '--namespace', args.namespace]
    print('Cluster:', current, args.namespace, flush=True)

    def read(*cmd):
        return json.loads(subprocess.check_output([*base, *cmd, '-o', 'json'], text=True))

    plan = []
    for deployment, container, image in changes:
        resource = 'deployment/' + deployment
        live = read('get', resource)
        spec = live['spec']['template']['spec']
        old = next((c['image'] for c in spec['containers'] if c['name'] == container), None)
        if not old:
            raise SystemExit(f'Missing container {resource}/{container}')
        if old == image:
            continue
        # Test that the container is still using the inspected image before replacing it.
        index = next(i for i, c in enumerate(spec['containers']) if c['name'] == container)
        path = f'/spec/template/spec/containers/{index}'
        patch = [
            dict(op='test', path='/metadata/uid', value=live['metadata']['uid']),
            dict(op='test', path=path + '/name', value=container),
            dict(op='test', path=path + '/image', value=old),
            dict(op='replace', path=path + '/image', value=image),
        ]
        cmd = ['patch', resource, '--type=json', '-p', json.dumps(patch)]
        read(*cmd, '--dry-run=server')
        plan.append((resource, cmd))
        print(resource, container, old, '->', image, flush=True)
    if not args.apply:
        print(f'Server dry run completed. {len(plan)} changes, none applied.')
        return
    for deployment, _, _ in changes:
        resource = 'deployment/' + deployment
        if not any(name == resource for name, _ in plan):
            subprocess.run([*base, 'rollout', 'status', resource, '--timeout=600s'], check=True)
    for resource, cmd in plan:
        subprocess.run([*base, *cmd], check=True)
        subprocess.run([*base, 'rollout', 'status', resource, '--timeout=600s'], check=True)
    for deployment, container, image in changes:
        state = read('get', 'deployment/' + deployment)
        containers = state['spec']['template']['spec']['containers']
        if not any(c['name'] == container and c['image'] == image for c in containers):
            raise SystemExit(f'Image changed after rollout on {deployment}. Check GitOps.')


if __name__ == '__main__':
    main()
