import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dependency_policy as policy
import pr_preflight
from split_capture_lock import blocks, split_capture


class DependencyEvidenceTests(unittest.TestCase):
    @patch.dict('os.environ', GITHUB_ACTIONS='false')
    @patch('sys.stderr', new_callable=io.StringIO)
    @patch('pr_preflight.subprocess.run')
    def test_strict_audit_distinguishes_findings_from_incomplete_scans(self, run, errors):
        dep = {'name': 'pillow', 'version': '13.0.0', 'vulns': []}
        run.return_value.returncode = 0
        run.return_value.stdout = json.dumps({'dependencies': [dep]})
        self.assertEqual(pr_preflight.audit(), 0)
        run.return_value.returncode = 1
        self.assertNotEqual(pr_preflight.audit(), 0)
        for fixes in ([], ['13.0.1']):
            finding = dict(dep, vulns=[{'id': 'CVE-2026-137940', 'fix_versions': fixes}])
            run.return_value.stdout = json.dumps({'dependencies': [finding]})
            self.assertNotEqual(pr_preflight.audit(), 0)
            self.assertIn('pillow 13.0.0: CVE-2026-137940', errors.getvalue())
        self.assertIn('no fix listed', errors.getvalue())
        self.assertIn('13.0.1', errors.getvalue())
        run.return_value.returncode = 0
        for report in ('', '{"dependencies": []}', '{"dependencies": [{"skip_reason": "offline"}]}'):
            run.return_value.stdout = report
            self.assertNotEqual(pr_preflight.audit(), 0)
        self.assertIn('Runtime audit incomplete', errors.getvalue())

    def test_combined_preflight_reports_both_checks_and_preserves_failure(self):
        with patch('sys.argv', ['pr_preflight.py']), patch.object(pr_preflight, 'django_checks', return_value=1), \
                patch.object(pr_preflight, 'audit', return_value=0) as audit:
            self.assertNotEqual(pr_preflight.main(), 0)
            audit.assert_called_once()

    def test_capture_environment_includes_all_runtime_pins(self):
        root = Path(__file__).resolve().parents[1]

        runtime = (root / 'requirements-lock.txt').read_text(encoding='utf-8')
        capture = (root / 'requirements-changelog-capture.txt').read_text(encoding='utf-8')
        self.assertEqual(capture.splitlines().count('-r requirements-lock.txt'), 1)
        self.assertFalse(blocks(runtime).keys() & blocks(capture).keys())
        self.assertIn('playwright', blocks(capture))

    def test_split_preserves_capture_hashes_and_rejects_runtime_drift(self):
        shared = 'shared==1 \\\n    --hash=sha256:abc\n'
        extra = 'extra==2 \\\n    --hash=sha256:def\n'
        output = split_capture(shared, shared + '    # via runtime\n' + extra)
        self.assertIn('-r requirements-lock.txt\n' + extra, output)
        self.assertNotIn('shared==', output)
        for invalid in ('', shared.replace('abc', 'bad'), shared.replace('==1', '==2')):
            with self.assertRaises(ValueError):
                split_capture(shared, invalid + extra)

    def test_dependabot_can_resolve_root_pip_includes(self):
        root = Path(__file__).resolve().parents[1]
        manifests = {p.name: p for p in root.glob('requirements*') if p.suffix in {'.in', '.txt'}}
        for name, manifest in manifests.items():
            for line in manifest.read_text(encoding='utf-8').splitlines():
                fields = line.partition('#')[0].split(maxsplit=1)
                if fields and fields[0] in {'-r', '-c', '--requirement', '--constraint'}:
                    with self.subTest(manifest=name, directive=line):
                        self.assertIn(fields[1], manifests.keys())

    def test_only_runtime_is_audited(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for lock in Path(__file__).resolve().parents[1].glob('requirements*'):
                (root / lock.name).write_bytes(lock.read_bytes())
            for outcome in ('failure', 'skipped', 'cancelled', None):
                with self.assertRaises(ValueError):
                    policy.coverage(root, outcome)
            with self.assertRaises(ValueError):
                policy.coverage(root, 'success', 'exception')
            evidence = policy.coverage(root, 'success')
            self.assertEqual(evidence['runtime']['status'], 'passed')
            self.assertEqual(evidence['tooling']['status'], 'pending')
            self.assertEqual(evidence['windows']['status'], 'development-only')
            self.assertEqual(evidence['unfixed_image_items'], 'pending')
            (root / 'requirements-lock.txt').write_bytes(b'changed')
            self.assertNotEqual(policy.coverage(root, 'success'), evidence)
            (root / 'requirements-ci.txt').unlink()
            with self.assertRaises(FileNotFoundError):
                policy.coverage(root, 'success')

    def test_release_requires_full_exact_attempt_not_a_routing_success(self):
        jobs = [{'name': name, 'status': 'completed', 'conclusion': 'success', 'run_id': 32, 'run_attempt': 2,
                 'head_sha': 'a' * 40} for name in ('Classify CI event', 'Workflow and shell validation',
                 'Django Validation', 'Python dependency audit', 'Build, scan, and publish SBOM')]
        jobs[3]['steps'] = [{'name': 'Audit locked dependencies', 'conclusion': 'success'}]
        page = {'jobs': jobs, 'total_count': len(jobs)}
        with self.assertRaises(ValueError):
            policy.verify_jobs(page, 32, 2, 'a' * 40)
        jobs[3]['steps'] = [{'name': 'Audit locked dependencies (strict)', 'conclusion': 'success'}]
        self.assertEqual(policy.verify_jobs(page, 32, 2, 'a' * 40), 'passed')
        for field, value in [('conclusion', 'skipped'), ('run_attempt', 1), ('head_sha', 'b' * 40),
                             ('steps', [{'name': 'Audit locked dependencies (strict)', 'conclusion': 'failure'}])]:
            with self.subTest(field=field):
                bad = jobs.copy()
                bad[3] = dict(jobs[3], **{field: value})
                with self.assertRaises(ValueError):
                    policy.verify_jobs(dict(page, jobs=bad), 32, 2, 'a' * 40)
        with self.assertRaises(ValueError):
            policy.verify_jobs(dict(page, total_count=99), 32, 2, 'a' * 40)
