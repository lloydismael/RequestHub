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


def deployed_binding(jobs, artifacts, env):
    run, attempt = env['RELEASE_RUN'], env['RELEASE_ATTEMPT']
    deployments = [job for job in jobs['jobs'] if job['name'] == 'Migrate and update production image']
    if len(deployments) != 1:
        raise ValueError('Expected exactly one production deployment job')
    deploy = deployments[0]
    if (jobs['total_count'] != len(jobs['jobs']) or deploy['run_id'] != int(run)
            or deploy['run_attempt'] != int(attempt) or deploy['head_sha'] != env['RELEASE_SHA']
            or deploy['status'] != 'completed'):
        raise ValueError('Unexpected release job identity')
    if deploy['conclusion'] == 'skipped':
        return None
    steps = [step['conclusion'] for step in deploy['steps']
             if step['name'] == 'Run controlled deployment and rollback checks']
    if deploy['conclusion'] != 'success' or steps != ['success']:
        raise ValueError('No verified production deployment')
    prefix = f'verified-release-{run}-{attempt}-'
    matches = [item['name'][len(prefix):] for item in artifacts['artifacts']
               if item['name'].startswith(prefix) and not item['expired']]
    if (artifacts['total_count'] != len(artifacts['artifacts']) or len(matches) != 1
            or not re.fullmatch('[0-9a-f]{64}', matches[0])):
        raise ValueError('Missing, expired or ambiguous verified release bundle')
    return matches[0]


def publication_identity(root, env):
    record = json.loads((root / 'binding.json').read_bytes())
    identity = dict(record['identity'], GITHUB_RUN_ID=env['RELEASE_RUN'], GITHUB_RUN_ATTEMPT=env['RELEASE_ATTEMPT'],
                    GITHUB_REPOSITORY=env['GITHUB_REPOSITORY'], RELEASE_SHA=env['RELEASE_SHA'], IMAGE_NAME=env['IMAGE_NAME'])
    verify(root, identity, env['EXPECTED_BINDING'])
    if (not re.fullmatch(r'v[0-9]+\.[0-9]', identity['RELEASE_VERSION'])
            or not re.fullmatch('sha256:[0-9a-f]{64}', record['image_config'])):
        raise ValueError('Invalid deployed image metadata')
    return {'RELEASE_VERSION': identity['RELEASE_VERSION'], 'RELEASE_DIGEST': identity['RELEASE_DIGEST'],
            'TESTED_IMAGE_ID': record['image_config']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=['check', 'bind', 'verify', 'deployment', 'publication'])
    parser.add_argument('directory', type=Path)
    args = parser.parse_args()
    if args.operation == 'check':
        report_hashes(args.directory)
    elif args.operation == 'deployment':
        jobs = json.loads((args.directory / 'jobs.json').read_bytes())
        artifacts = json.loads((args.directory / 'artifacts.json').read_bytes())
        checksum = deployed_binding(jobs, artifacts, os.environ)
        if checksum:
            print(f'binding={checksum}')
    elif args.operation == 'publication':
        for name, value in publication_identity(args.directory, os.environ).items():
            print(f'{name}={value}')
    elif args.operation == 'bind':
        digest = bind(args.directory, os.environ, os.environ['TESTED_IMAGE_ID'], os.environ['PULLED_IMAGE_ID'])
        print(f'binding={digest}')
    else:
        verify(args.directory, os.environ, os.environ['EXPECTED_BINDING'])


if __name__ == '__main__':
    main()
