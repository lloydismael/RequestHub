"""Report CI and scan coverage from a saved GitHub REST metadata snapshot, offline."""

import argparse
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

from analyze_actions_runs import HEAVY_CHECKS, _timestamp, check_status, ci_status, combined_status

CI = '.github/workflows/container-security.yml'
CODEQL = 'dynamic/github-code-scanning/codeql'
LANGUAGES = ('python', 'javascript-typescript', 'actions')
IMAGE_JOB = 'Build, scan, and publish SBOM'


def _sha(value):
    if not isinstance(value, str) or not re.fullmatch('[0-9a-f]{40}', value):
        raise ValueError('Expected a full Git commit SHA')
    return value


def _attempt(data, key, path, head, branch):
    """Only use a complete job export from this exact run attempt."""
    run = data.get(key) or {}
    page = data.get(key + '_jobs') or {}
    jobs = page.get('jobs')
    if (not run or not jobs or len(jobs) != page.get('total_count')
            or run['repository']['full_name'] != data['repository'] or run['path'] != path
            or run['head_sha'] != head or run['head_branch'] != branch
            or not isinstance(run['id'], int) or not isinstance(run['run_attempt'], int)
            or run['id'] < 1 or run['run_attempt'] < 1):
        return {}
    start = _timestamp(run.get('run_started_at'))
    end = _timestamp(run.get('updated_at'))
    if not start or not end or end < start:
        return {}
    indexed = {}
    for job in jobs:
        if (job.get('run_id') != run['id'] or job.get('run_attempt') != run['run_attempt']
                or job['name'] in indexed):
            return {}
        if job.get('conclusion') != 'skipped':
            started, completed = _timestamp(job.get('started_at')), _timestamp(job.get('completed_at'))
            if (started and started < start) or (completed and run['status'] == 'completed' and completed > end):
                return {}
        indexed[job['name']] = job
    return indexed


def _published(rows, job, tool, category, ref, sha):
    if rows is None or not job:
        return 'unknown'
    start, end = _timestamp(job.get('started_at')), _timestamp(job.get('completed_at'))
    if not start or not end or end < start:
        return 'incomplete'
    # REST analyses have no workflow attempt ID. Never borrow an earlier attempt's result.
    key = CODEQL + ':analyze' if tool == 'CodeQL' else CI + ':image-scan'
    matches = [row for row in rows if row['tool']['name'] == tool and row['analysis_key'] == key
               and row['category'] == category and row['ref'] == ref and row['commit_sha'] == sha
               and (stamp := _timestamp(row.get('created_at'))) and start <= stamp <= end]
    if not matches:
        return 'incomplete'
    if len(matches) != 1 or 'error' not in matches[0]:
        return 'unknown'
    return 'complete' if matches[0]['error'] == '' else 'failed'


def _codeql(data, rows, key, head, branch, ref):
    run = data.get(key) or {}
    jobs = _attempt(data, key, CODEQL, head, branch)
    if run.get('event') not in ('dynamic', 'schedule'):
        jobs = {}
    expected = {f'Analyze ({lang})' for lang in LANGUAGES}
    status = ci_status(run, list(jobs.values()), expected) if jobs else 'unknown'
    categories = {lang: _published(rows, jobs.get(f'Analyze ({lang})'), 'CodeQL',
                                   '/language:' + lang, ref, head) for lang in LANGUAGES}
    return status, categories


def _trivy(rows, job, fork, ref, sha):
    if not job:
        return 'unknown', 'unknown'
    steps = {step['name']: step.get('conclusion') for step in job.get('steps', [])}
    scan = steps.get('Run Trivy vulnerability scanner')
    execution = check_status(dict(job, conclusion=scan))
    upload = steps.get('Upload Trivy SARIF')
    if fork and upload == 'skipped':
        artifact = steps.get('Upload Trivy report artifact')
        if execution == 'complete' and artifact == 'success':
            return execution, 'fork-artifact'
        return execution, 'failed' if artifact == 'failure' else 'incomplete'
    if upload != 'success':
        return execution, 'failed' if upload == 'failure' else 'incomplete'
    return execution, _published(rows, job, 'Trivy', CI + ':image-scan', ref, sha)


def _freshness(data, rows, now):
    run = data.get('scheduled') or {}
    finished = _timestamp(run.get('updated_at'))
    scheduled = run.get('event') == 'schedule' or (run.get('event') == 'dynamic' and run.get('name') == 'Scheduled')
    if scheduled and finished and finished <= now:
        status, categories = _codeql(data, rows, 'scheduled', _sha(run['head_sha']), 'master', 'refs/heads/master')
        if status == 'complete' and combined_status(categories.values()) == 'complete':
            age = now - finished
            return {'status': 'stale' if age > timedelta(days=8) else 'fresh',
                    'age_seconds': int(age.total_seconds())}
    return {'status': 'unknown', 'age_seconds': None}


def _run_details(run):
    def utc(field):
        stamp = _timestamp(run.get(field))
        return stamp.isoformat() if stamp else None

    repo = run['repository']['full_name']
    attempt = run['run_attempt']
    return {'event': run['event'], 'head_sha': run['head_sha'], 'attempt': attempt,
            'started_at': utc('run_started_at'), 'updated_at': utc('updated_at'),
            'conclusion': run.get('conclusion'),
            'url': f"https://github.com/{repo}/actions/runs/{run['id']}/attempts/{attempt}"}


def report(data, as_of=None):
    now = datetime.now(UTC) if as_of is None else _timestamp(as_of)
    if now is None:
        raise ValueError('Expected a timezone-aware timestamp')
    repo, target = data['repository'], data['target']
    if not re.fullmatch(r'[\w.-]+/[\w.-]+', repo):
        raise ValueError('Expected repository owner/name')
    ci = data.get('ci') or {}
    pr_linked = False
    if 'number' in target:
        number = target['number']
        if type(number) is not int or number < 1:
            raise ValueError('Expected a positive pull request number')
        head, base = _sha(target['head']['sha']), _sha(target['base']['sha'])
        tested = _sha(target['merge_commit_sha'])
        source = target['head']['repo']['full_name']
        merge = data.get('merge') or {}
        current = (target['base']['ref'] == 'master' and merge.get('sha') == tested
                   and [p['sha'] for p in merge.get('parents', [])] == [base, head]
                   and ci.get('event') == 'pull_request')
        branch = ref = f'refs/pull/{number}/head'
        image_ref = f'refs/pull/{number}/merge'
        ci_branch = target['head']['ref']
        links = ci.get('pull_requests') or []
        pr_linked = any(pr['number'] == number and pr['base']['sha'] == base
                        and pr['head']['sha'] == head for pr in links)
        # Fork runs have no SARIF merge publication to corroborate the tested base.
        if links or source != repo:
            current = current and pr_linked
    else:
        head = tested = _sha(target['sha'])
        source = repo
        branch = ci_branch = target['branch']
        ref = image_ref = f'refs/heads/{branch}'
        current = branch in ('master', 'dev') and ci.get('event') in ('push', 'workflow_dispatch')
    current = current and (ci.get('head_repository') or {}).get('full_name') == source
    jobs = _attempt(data, 'ci', CI, head, ci_branch) if current else {}
    analyses = data.get('analyses') or {}
    rows = (analyses.get('items') if analyses.get('complete') is True
            and analyses.get('repository') == repo else None)
    ql_status, categories = _codeql(data, rows, 'codeql', head, branch, ref)
    image_status, categories['Trivy'] = _trivy(rows, jobs.get(IMAGE_JOB), source != repo, image_ref, tested)
    audit = check_status(jobs['Python dependency audit']) if 'Python dependency audit' in jobs else 'unknown'
    overall = ci_status(ci, list(jobs.values()), HEAVY_CHECKS) if jobs else 'unknown'
    if 'number' in target and not pr_linked and categories['Trivy'] != 'complete':
        if overall == 'complete':
            overall = 'unknown'
        if image_status == 'complete':
            image_status = 'unknown'
    execution = combined_status([ql_status, image_status, audit])
    if ci.get('conclusion') == 'cancelled' and execution == 'complete':
        execution = 'incomplete'
    return {
        'repository': repo, 'as_of': now.isoformat(), 'ref': ref, 'head_sha': head,
        'base_sha': target.get('base', {}).get('sha'), 'tested_sha': tested,
        'runs': {key: _run_details(data[key]) for key in ('ci', 'codeql', 'scheduled') if data.get(key)},
        'expected_jobs': sorted(HEAVY_CHECKS),
        'checks': {'CodeQL': ql_status, 'Trivy': image_status, 'Python dependency audit': audit},
        'scheduled_master': _freshness(data, rows, now),
        'scan_execution': execution,
        'publication': combined_status(['complete' if value == 'fork-artifact' else value
                                        for value in categories.values()]),
        'categories': categories,
        'overall_ci': overall,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', required=True, type=Path, help='JSON export described in docs/ci-workflow-testing.md')
    parser.add_argument('--as-of', help='ISO 8601 timestamp with timezone for reproducible freshness checks')
    args = parser.parse_args()
    try:
        data = json.loads(args.snapshot.read_text(encoding='utf-8-sig'))
        result = report(data, args.as_of)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        parser.exit(1, 'Cannot read coverage snapshot. Check the export fields and timezone-aware timestamps.\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
