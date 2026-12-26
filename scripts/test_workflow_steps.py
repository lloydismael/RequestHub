import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from workflow_test_utils import ROOT, read_run_block

BASH = os.environ.get('TEST_BASH') or shutil.which('bash')


class FastGateTests(unittest.TestCase):
    def script(self):
        try:
            return read_run_block('container-security.yml', 'Run fast regression checks')
        except ValueError as error:
            self.fail(str(error))

    def test_node_failure_stops_before_deployment_checks(self) -> None:
        """Stop the fast gate before deployment checks when the Node step fails."""
        script = self.script()
        result = subprocess.run([BASH, '-e', '-o', 'pipefail', '-c',
            'node() { return 42; }; bash() { echo unexpected-deployment; };\n' + script],
            check=False,
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 42, result.stderr)
        self.assertNotIn('unexpected-deployment', result.stdout)

    def test_deployment_check_failure_is_not_hidden(self) -> None:
        """Propagate deployment-check failures through the fast gate."""
        script = self.script()
        result = subprocess.run([BASH, '-e', '-o', 'pipefail', '-c',
            'node() { return 0; }; bash() { return 43; };\n' + script],
            check=False,
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 43, result.stderr)

    def test_actual_fast_checks_pass(self) -> None:
        """Exercise the configured fast gate with real local checks."""
        result = subprocess.run([BASH, '-e', '-o', 'pipefail', '-c', self.script()],
            check=False,
            cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn('PASS: success', result.stdout)
        self.assertIn('PASS: rollback-unhealthy', result.stdout)


class BuildInputTests(unittest.TestCase):
    workflows = [ROOT / '.github' / 'workflows' / name for name in ('container-security.yml', 'production-release.yml')]

    def test_external_actions_are_immutable(self):
        for path in [*self.workflows, ROOT / '.github/workflows/changelog-publication.yml']:
            for action in re.findall(r'^\s*(?:- )?uses:\s*(\S+)', path.read_text(encoding='utf-8'), re.M):
                with self.subTest(action=action):
                    self.assertRegex(action, r'@[0-9a-f]{40}$')

    def test_install_steps_reject_source_archives_even_with_a_matching_hash(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory, 'fixture-1.0.tar.gz')
            archive.write_bytes(b'not a wheel')
            lock = Path(directory, 'requirements.txt')
            digest = hashlib.sha256(archive.read_bytes()).hexdigest()
            lock.write_text(f'fixture==1.0 --hash=sha256:{digest}\n', encoding='ascii')
            policies = set()
            for path in [ROOT / 'Dockerfile', *self.workflows]:
                commands = re.findall(r'-m pip install (.*?) -r ', path.read_text(encoding='utf-8'))
                self.assertTrue(commands, path)
                for options in commands:
                    self.assertIn('--require-hashes', options.split())
                    policies.add(options)
            for options in policies:
                result = subprocess.run([sys.executable, '-m', 'pip', '--isolated', 'install', '--dry-run',
                                         '--ignore-installed', '--no-index', '--find-links', directory,
                                         *options.split(), '-r', str(lock)], capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn('No matching distribution found', result.stderr)


class ReleaseGateTests(unittest.TestCase):
    def test_verification_precedes_any_production_action(self):
        workflow = (ROOT / '.github/workflows/production-release.yml').read_text(encoding='utf-8')
        build, deploy = workflow.split('  deploy-production:', 1)
        for text, markers in (
            (build, ['dependency_policy.py --upstream', 'Build release image', 'Record tested image identity',
                     'Smoke-test final release container', 'Scan release image', 'image_evidence.py check',
                     'docker push', 'image_evidence.py bind', 'Retain verified release bundle']),
            (deploy, ['Download verified release bundle', 'image_evidence.py verify',
                      'Prepare protected migration configuration', 'Sign in to Azure', 'deploy-production.sh']),
        ):
            positions = [text.index(marker) for marker in markers]
            self.assertEqual(positions, sorted(positions))

    def test_publication_is_independent_and_checks_provenance_before_production_access(self):
        release = (ROOT / '.github/workflows/production-release.yml').read_text(encoding='utf-8')
        self.assertNotIn('  changelog-publication:', release)
        workflow = (ROOT / '.github/workflows/changelog-publication.yml').read_text(encoding='utf-8')
        self.assertIn('workflows: [Production Release]', workflow)
        self.assertIn('github.event.workflow_run.head_repository.full_name == github.repository', workflow)
        self.assertIn("github.event.workflow_run.conclusion == 'success'", workflow)
        self.assertNotIn('deploy-production.sh', workflow)
        self.assertNotIn('continue-on-error', workflow)
        markers = ['image_evidence.py deployment', 'environment: production', 'actions/download-artifact@',
                   'image_evidence.py publication', 'azure/login@', 'secrets.MIGRATION_ENV_FILE', '--changelog-only']
        positions = [workflow.index(marker) for marker in markers]
        self.assertEqual(positions, sorted(positions))

    def test_bundle_round_trip_blocks_deployment_after_a_report_changes(self):
        bind = read_run_block('production-release.yml', 'Bind registry image to the tested release')
        verify = read_run_block('production-release.yml', 'Verify release evidence')
        with tempfile.TemporaryDirectory() as directory:
            folder = Path(directory, 'release-bundle')
            folder.mkdir()
            (folder / 'release-sbom.spdx.json').write_text('{"spdxVersion":"SPDX-2.3","packages":[{}]}')
            report = folder / 'release-trivy.sarif'
            report.write_text('{"version":"2.1.0","runs":[{}]}')
            env = dict(os.environ, RUNNER_TEMP=directory, GITHUB_OUTPUT=str(Path(directory, 'outputs')),
                       IMAGE_NAME='example/image', RELEASE_VERSION='v12.3', RELEASE_SHA='a' * 40,
                       RELEASE_DIGEST='sha256:' + 'b' * 64, TESTED_IMAGE_ID='sha256:' + 'c' * 64,
                       UPSTREAM_RUN_ID='1', UPSTREAM_RUN_ATTEMPT='2', GITHUB_REPOSITORY='example/repo',
                       GITHUB_RUN_ID='3', GITHUB_RUN_ATTEMPT='1', AUDIT_OUTCOME='success')
            with (folder / 'dependency-policy.json').open('w') as output:
                subprocess.run([sys.executable, 'scripts/dependency_policy.py'], cwd=ROOT, env=env,
                               stdout=output, check=True)
            env['PATH'] = str(Path(sys.executable).parent) + os.pathsep + env['PATH']
            fake = '''
            python3() { python "$@"; }
            docker() {
                if [[ "$1" == pull ]]; then [[ "$4" == "$IMAGE_NAME@$RELEASE_DIGEST" ]];
                elif [[ "$1 $2" == 'image inspect' ]]; then echo "$TESTED_IMAGE_ID";
                else return 1; fi
            }
            '''
            for script in [bind, verify]:
                result = subprocess.run([BASH, '-e', '-c', fake + script], cwd=ROOT, env=env,
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                env['EXPECTED_BINDING'] = Path(env['GITHUB_OUTPUT']).read_text().strip().removeprefix('binding=')
            report.write_text('{"version":"2.1.0","runs":[{},{}]}')
            result = subprocess.run([BASH, '-e', '-c', fake + verify + '\necho unexpected-production-action'],
                                    cwd=ROOT, capture_output=True, text=True, env=env)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('checksum mismatch', result.stderr)
            self.assertNotIn('unexpected-production-action', result.stdout)


class ContainerRuntimeTests(unittest.TestCase):
    def test_container_uses_validated_python_runtime(self):
        dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
        workflow = (ROOT / '.github/workflows/container-security.yml').read_text(encoding='utf-8')
        self.assertRegex(dockerfile.splitlines()[0], r'^FROM python:3\.12\.\d+-alpine[\d.]+@sha256:[0-9a-f]{64}$')
        self.assertIn("python-version: '3.12'", workflow)
        self.assertIn('/usr/local/lib/python3.12/site-packages/', dockerfile)

    def test_dependabot_keeps_python_patch_updates_enabled(self):
        config = (ROOT / '.github/dependabot.yml').read_text(encoding='utf-8')
        docker_config = config.split('package-ecosystem: docker', 1)[1].split('package-ecosystem:', 1)[0]
        self.assertIn('dependency-name: python', docker_config)
        self.assertIn('version-update:semver-major', docker_config)
        self.assertIn('version-update:semver-minor', docker_config)
        self.assertNotIn('version-update:semver-patch', docker_config)


if __name__ == '__main__':
    unittest.main()
