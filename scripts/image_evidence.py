"""Bind release reports to a tested image and verify the downloaded bundle before deployment."""

import argparse
import hashlib
import json
import os
import re
from pathlib import Path

from dependency_policy import coverage

REPORTS = ('release-sbom.spdx.json', 'release-trivy.sarif', 'dependency-policy.json')
CONTEXT = ('GITHUB_REPOSITORY', 'GITHUB_RUN_ID', 'GITHUB_RUN_ATTEMPT', 'UPSTREAM_RUN_ID',
           'UPSTREAM_RUN_ATTEMPT', 'IMAGE_NAME', 'RELEASE_VERSION', 'RELEASE_SHA', 'RELEASE_DIGEST')


def report_hashes(root):
    hashes = {}
    for name in REPORTS:
        raw = (root / name).read_bytes()
        data = json.loads(raw)
        if name.endswith('.sarif'):
            valid = data.get('version') == '2.1.0' and isinstance(data.get('runs'), list) and data['runs']
        elif name.endswith('.spdx.json'):
            valid = (data.get('spdxVersion', '').startswith('SPDX-')
                     and isinstance(data.get('packages'), list) and data['packages'])
        else:
            valid = data == coverage(Path(__file__).resolve().parents[1], 'success', data['runtime']['status'])
        if not valid:
            raise ValueError(f'Invalid release evidence: {name}')
        hashes[name] = hashlib.sha256(raw).hexdigest()
    return hashes


def _identity(env):
    identity = {name: env[name] for name in CONTEXT}
    if (not all(identity.values()) or not re.fullmatch('sha256:[a-f0-9]{64}', identity['RELEASE_DIGEST'])
            or not re.fullmatch('[a-f0-9]{40}', identity['RELEASE_SHA'])):
        raise ValueError('Invalid release identity')
    return identity


def bind(root, env, tested_id, pulled_id):
    # The manifest digest identifies the registry object. Compare the two *config* IDs to each other.
    if not re.fullmatch('sha256:[a-f0-9]{64}', tested_id) or tested_id != pulled_id:
        raise ValueError('Registry image differs from the tested image')
    record = {'identity': _identity(env), 'image_config': tested_id, 'files': report_hashes(root)}
    raw = json.dumps(record, sort_keys=True, indent=2).encode('utf-8')
    (root / 'binding.json').write_bytes(raw)
    return hashlib.sha256(raw).hexdigest()


def verify(root, env, expected):
    raw = (root / 'binding.json').read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError('Binding checksum mismatch')
    record = json.loads(raw)
    if record['identity'] != _identity(env) or record['files'] != report_hashes(root):
        raise ValueError('Release identity or evidence checksum mismatch')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['check', 'bind', 'verify'])
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    if args.operation == 'check':
        report_hashes(args.directory)
    elif args.operation == 'bind':
        digest = bind(args.directory, os.environ, os.environ['TESTED_IMAGE_ID'], os.environ['PULLED_IMAGE_ID'])
        print(f'binding={digest}')
    else:
        verify(args.directory, os.environ, os.environ['EXPECTED_BINDING'])


if __name__ == '__main__':
    main()
