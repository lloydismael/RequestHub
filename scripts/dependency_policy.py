"""Bind the existing runtime audit to its lock and exact upstream CI attempt."""

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

from analyze_actions_runs import HEAVY_CHECKS
import pillow_exception

LOCKS = {
    'runtime': 'requirements-lock.txt', 'tests': 'requirements-ci.txt', 'tooling': 'requirements-tooling.txt',
    'capture': 'requirements-changelog-capture.txt', 'decoder': 'requirements-evidence.txt',
    'windows': 'requirements-windows.txt', 'preview': 'requirements-live-preview.txt',
}
REQUIRED = HEAVY_CHECKS | {'Classify CI event', 'Workflow and shell validation'}


def coverage(root, audit_outcome, policy='passed'):
    if audit_outcome != 'success':
        raise ValueError('Runtime audit did not pass; no passing evidence can be issued')
    result = {'unfixed_image_items': 'pending'}
    for name, filename in LOCKS.items():
        content = (root / filename).read_bytes()
        if not content.strip():
            raise ValueError(f'Empty lock: {filename}')
        status = 'development-only' if name in ('windows', 'preview') else 'pending'
        result[name] = {'file': filename, 'sha256': hashlib.sha256(content).hexdigest(),
                        'status': 'passed' if name == 'runtime' else status}
    if policy == 'exception':
        pillow_exception.require_active(result['runtime']['sha256'])
        result['runtime'].update(status='exception', advisory=pillow_exception.CVE,
                                 expires=pillow_exception.EXPIRES.isoformat(), package='pillow==13.0.0')
    elif policy != 'passed':
        raise ValueError('Missing runtime audit decision')
    return result


def verify_jobs(page, run_id, attempt, revision):
    jobs = page['jobs']
    if len(jobs) != page['total_count']:
        raise ValueError('Incomplete CI job export')
    for name in REQUIRED:
        matches = [job for job in jobs if job['name'] == name]
        if len(matches) != 1:
            raise ValueError(f'Expected one {name} job')
        job = matches[0]
        if (job['run_id'] != run_id or job['run_attempt'] != attempt or job['head_sha'] != revision
                or job['status'] != 'completed' or job['conclusion'] != 'success'):
            raise ValueError(f'No successful {name} job for this revision and attempt')
        if name == 'Python dependency audit':
            outcomes = [step['conclusion'] for step in job['steps'] if step['name'] == 'Audit locked dependencies']
            if outcomes != ['success']:
                raise ValueError('Missing successful runtime audit step')
            markers = [step['conclusion'] for step in job['steps'] if step['name'] == 'Record Pillow risk acceptance']
            if markers not in (['success'], ['skipped']):
                raise ValueError('Missing or invalid risk acceptance record')
    return 'exception' if markers == ['success'] else 'passed'


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--upstream', action='store_true', help='Read the upstream attempt jobs JSON from stdin')
    args = parser.parse_args()
    if args.upstream:
        policy = verify_jobs(json.load(sys.stdin), int(os.environ['UPSTREAM_RUN_ID']),
                             int(os.environ['UPSTREAM_RUN_ATTEMPT']), os.environ['RELEASE_SHA'])
        outcome = 'success'
    else:
        outcome = os.environ['AUDIT_OUTCOME']
        policy = os.environ.get('AUDIT_POLICY', 'passed')
    print(json.dumps(coverage(Path.cwd(), outcome, policy), indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
