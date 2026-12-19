import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import scan_coverage


REPO = 'lloydismael/RequestHub'
HEAD, MERGE, BASE = 'a' * 40, 'b' * 40, 'c' * 40
START, END = '2026-12-19T11:11:38Z', '2026-12-19T11:14:49Z'
CI = '.github/workflows/container-security.yml'
QL = 'dynamic/github-code-scanning/codeql'


def run(run_id, path, event, branch, name):
    return {'id': run_id, 'path': path, 'event': event, 'head_branch': branch, 'name': name,
            'repository': {'full_name': REPO}, 'head_repository': {'full_name': REPO},
            'head_sha': HEAD, 'run_attempt': 1, 'run_started_at': START, 'updated_at': END,
            'status': 'completed', 'conclusion': 'success'}


def jobs(run_id, names):
    return {'total_count': len(names), 'jobs': [
        {'run_id': run_id, 'run_attempt': 1, 'name': name, 'started_at': START,
         'completed_at': END, 'conclusion': 'success'} for name in names]}


def snapshot():
    languages = ['python', 'actions', 'javascript-typescript']
    ci_jobs = jobs(1, ['Django Validation', 'Python dependency audit', 'Build, scan, and publish SBOM'])
    ci_jobs['jobs'][2]['steps'] = [
        {'name': name, 'conclusion': 'success'} for name in (
            'Run Trivy vulnerability scanner', 'Upload Trivy SARIF', 'Upload Trivy report artifact')]
    rows = [{'tool': {'name': 'CodeQL'}, 'ref': 'refs/pull/169/head', 'commit_sha': HEAD,
             'analysis_key': QL + ':analyze', 'category': '/language:' + lang,
             'created_at': '2026-12-19T11:12:44Z', 'error': ''} for lang in languages]
    rows.append({'tool': {'name': 'Trivy'}, 'ref': 'refs/pull/169/merge', 'commit_sha': MERGE,
                 'analysis_key': CI + ':image-scan', 'category': CI + ':image-scan',
                 'created_at': '2026-12-19T11:13:44Z', 'error': ''})
    return {
        'repository': REPO,
        'target': {'number': 169, 'head': {'sha': HEAD, 'ref': 'dev', 'repo': {'full_name': REPO}},
                   'base': {'ref': 'master', 'sha': BASE}, 'merge_commit_sha': MERGE},
        'merge': {'sha': MERGE, 'parents': [{'sha': BASE}, {'sha': HEAD}]},
        'ci': run(1, CI, 'pull_request', 'dev', 'Container Security'), 'ci_jobs': ci_jobs,
        'codeql': run(2, QL, 'dynamic', 'refs/pull/169/head', 'PR #169'),
        'codeql_jobs': jobs(2, [f'Analyze ({lang})' for lang in languages]),
        'analyses': {'repository': REPO, 'complete': True, 'items': rows},
    }


class CoverageTests(unittest.TestCase):
    def test_failed_tests_do_not_erase_successful_scan_evidence(self):
        data = snapshot()
        data['ci']['conclusion'] = data['ci_jobs']['jobs'][0]['conclusion'] = 'failure'
        report = scan_coverage.report(data)
        self.assertEqual(report['scan_execution'], 'complete')
        self.assertEqual(report['publication'], 'complete')
        self.assertEqual(report['overall_ci'], 'failed')

    def test_only_the_tested_revision_and_attempt_count(self):
        for path, value in [
            (('target', 'base', 'sha'), 'd' * 40), (('target', 'head', 'sha'), 'd' * 40),
            (('ci', 'run_attempt'), 2), (('codeql', 'repository', 'full_name'), 'other/repo'),
            (('analyses', 'items', 3, 'commit_sha'), HEAD),
            (('analyses', 'items', 1, 'ref'), 'refs/heads/master'),
            (('analyses', 'items', 0, 'created_at'), '2026-12-18T11:12:44Z'),
        ]:
            with self.subTest(path=path):
                data = snapshot()
                record = data
                for key in path[:-1]:
                    record = record[key]
                record[path[-1]] = value
                self.assertNotEqual(scan_coverage.report(data)['publication'], 'complete')

    def test_old_merge_cannot_supply_a_pass_for_a_new_base(self):
        data = snapshot()
        data['target']['base']['sha'] = data['merge']['parents'][0]['sha'] = 'd' * 40
        data['target']['merge_commit_sha'] = data['merge']['sha'] = 'e' * 40
        result = scan_coverage.report(data)
        self.assertEqual(result['publication'], 'incomplete')
        self.assertEqual(result['overall_ci'], 'unknown')
        self.assertNotEqual(result['scan_execution'], 'complete')

    def test_ambiguous_publication_is_not_a_pass(self):
        data = snapshot()
        data['analyses']['items'].append(dict(data['analyses']['items'][0]))
        self.assertEqual(scan_coverage.report(data)['publication'], 'unknown')

    def test_absent_failed_and_unavailable_publication_are_distinct(self):
        data = snapshot()
        data['analyses']['items'][0]['error'] = 'processing failed'
        self.assertEqual(scan_coverage.report(data)['publication'], 'failed')
        data['analyses']['items'].pop(0)
        self.assertEqual(scan_coverage.report(data)['publication'], 'incomplete')
        data['analyses']['complete'] = False
        self.assertEqual(scan_coverage.report(data)['publication'], 'unknown')
        data['analyses'] = None
        self.assertEqual(scan_coverage.report(data)['publication'], 'unknown')
        data['ci_jobs']['total_count'] += 1
        self.assertEqual(scan_coverage.report(data)['overall_ci'], 'unknown')

    def test_fork_requires_successful_local_scan_and_artifact(self):
        data = snapshot()
        data['target']['head']['repo']['full_name'] = 'fork/RequestHub'
        data['ci']['head_repository']['full_name'] = 'fork/RequestHub'
        data['analyses']['items'].pop()
        steps = data['ci_jobs']['jobs'][2]['steps']
        steps[1]['conclusion'] = 'skipped'
        data['ci']['pull_requests'] = [{'number': 169, 'head': {'sha': HEAD}, 'base': {'sha': 'd' * 40}}]
        self.assertEqual(scan_coverage.report(data)['publication'], 'unknown')
        data['ci']['pull_requests'][0]['base']['sha'] = BASE
        result = scan_coverage.report(data)
        self.assertEqual(result['publication'], 'complete')
        self.assertEqual(result['categories']['Trivy'], 'fork-artifact')
        steps[2]['conclusion'] = 'skipped'
        self.assertEqual(scan_coverage.report(data)['publication'], 'incomplete')
        steps[0]['conclusion'] = 'failure'
        self.assertEqual(scan_coverage.report(data)['scan_execution'], 'failed')

    def test_scheduled_master_freshness_requires_verified_scheduled_publication(self):
        data = snapshot()
        data['scheduled'] = run(3, QL, 'dynamic', 'master', 'Scheduled')
        data['scheduled_jobs'] = copy.deepcopy(data['codeql_jobs'])
        for job in data['scheduled_jobs']['jobs']:
            job['run_id'] = 3
        data['analyses']['items'].extend([dict(row, ref='refs/heads/master')
                                          for row in data['analyses']['items'][:3]])
        for now, expected in [('2026-12-27T11:14:49Z', 'fresh'), ('2026-12-27T11:14:50Z', 'stale')]:
            result = scan_coverage.report(data, as_of=now)
            self.assertEqual(result['scheduled_master']['status'], expected)
        for changes in [{'updated_at': None}, {'name': 'Push on master'}, {'head_branch': 'dev'},
                        {'conclusion': 'failure'}]:
            with self.subTest(changes=changes):
                sample = dict(data, scheduled=dict(data['scheduled'], **changes))
                result = scan_coverage.report(sample, as_of='2026-12-27T11:14:49Z')
                self.assertEqual(result['scheduled_master']['status'], 'unknown')
        data['analyses']['items'].pop()
        self.assertEqual(scan_coverage.report(data)['scheduled_master']['status'], 'unknown')

    def test_replay_reports_attempt_identity_without_exposing_raw_metadata(self):
        data = snapshot()
        data['ci']['conclusion'] = data['ci_jobs']['jobs'][0]['conclusion'] = 'failure'
        data['ci']['html_url'] = 'untrusted link'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, 'snapshot.json')
            command = [sys.executable, str(Path(__file__).with_name('scan_coverage.py')),
                       '--snapshot', str(path), '--as-of', END]
            path.write_text(json.dumps(data), encoding='utf-8-sig')
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads(result.stdout)
            self.assertEqual(record['overall_ci'], 'failed')
            self.assertEqual(record['head_sha'], HEAD)
            self.assertEqual(record['tested_sha'], MERGE)
            self.assertEqual(record['runs']['ci']['url'], f'https://github.com/{REPO}/actions/runs/1/attempts/1')
            self.assertEqual(record['runs']['ci']['event'], 'pull_request')
            self.assertEqual(len(record['expected_jobs']), 3)
            self.assertNotIn('untrusted link', result.stdout)
            path.write_text('{"repository": null}', encoding='utf-8')
            result = subprocess.run(command, capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn('Traceback', result.stderr)

    def test_cancelled_attempt_and_invalid_time_window_do_not_count_as_passes(self):
        data = snapshot()
        data['ci']['conclusion'] = 'cancelled'
        self.assertEqual(scan_coverage.report(data)['scan_execution'], 'incomplete')
        data['codeql']['run_started_at'] = '2026-12-19T11:13:00Z'
        self.assertNotEqual(scan_coverage.report(data)['publication'], 'complete')

    def test_master_requires_its_own_publication(self):
        data = snapshot()
        data['target'] = {'branch': 'master', 'sha': HEAD}
        data['ci'].update(event='push', head_branch='master')
        data['codeql']['head_branch'] = 'master'
        for row in data['analyses']['items']:
            row.update(ref='refs/heads/master', commit_sha=HEAD)
        self.assertEqual(scan_coverage.report(data)['publication'], 'complete')
        data['analyses']['items'].pop()
        self.assertEqual(scan_coverage.report(data)['publication'], 'incomplete')
