"""Run the database-free Django regressions and strict runtime audit used by CI."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]


def report_failure(message):
    print(message, file=sys.stderr)
    if os.environ.get('GITHUB_ACTIONS') == 'true' and os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as summary:
            print('### PR preflight failed\n', file=summary)
            for line in message.splitlines():
                print('    ' + line, file=summary)
    return 1


def django_checks():
    env = dict(os.environ, PYTHON_DOTENV_DISABLED='1', DJANGO_DEBUG='True',
               DJANGO_ALLOWED_HOSTS='localhost,127.0.0.1,testserver', DB_HOST='127.0.0.1')
    result = subprocess.run([
        sys.executable, 'manage.py', 'test', '--settings=request_hub.settings_ci', '--noinput',
        'accounts.test_recovery.RecoverySchemaTests', 'hub.test_release_health.DebugLaunchVersionTests',
    ], cwd=ROOT, env=env)
    if result.returncode:
        return report_failure('Check backup coverage for new hub models and the VS Code launch environment.\n'
                              'Reproduce: python scripts/pr_preflight.py --django')
    return 0


def audit(python=sys.executable):
    if not Path(python).is_file():
        return report_failure('Audit interpreter missing. See the Python 3.12 setup in docs/ci-workflow-testing.md.')
    command = [str(Path(python).absolute()), '-m', 'pip_audit', '--strict', '--require-hashes',
               '-r', 'requirements-lock.txt', '--format', 'json']
    if sys.platform == 'win32':
        command.extend(['-r', 'requirements-windows.txt'])
    result = subprocess.run(command, cwd=ROOT, stdout=subprocess.PIPE,
                            env=dict(os.environ, PIP_ONLY_BINARY=':all:'))
    try:
        dependencies = json.loads(result.stdout)['dependencies']
        if not dependencies or not isinstance(dependencies, list):
            raise ValueError('empty audit')
        findings = []
        for dep in dependencies:
            if not dep['name'] or not dep['version'] or 'skip_reason' in dep or not isinstance(dep['vulns'], list):
                raise ValueError('incomplete audit')
            for vuln in dep['vulns']:
                fixes = ', '.join(vuln['fix_versions']) or 'no fix listed'
                findings.append(f"{dep['name']} {dep['version']}: {vuln['id']} ({fixes})")
    except (KeyError, TypeError, ValueError):
        return report_failure('Runtime audit incomplete. Check Python 3.12, pip-audit, lock hashes and network access.')
    if findings:
        return report_failure('Runtime audit blocked. Update affected locks when a fix is available.\n'
                              + '\n'.join(findings) + '\nReproduce: python scripts/pr_preflight.py --audit')
    if result.returncode:
        return report_failure('Runtime audit failed without a usable verdict. See pip-audit diagnostics.')
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--django', action='store_true', help='Run only the database-free Django checks')
    group.add_argument('--audit', action='store_true', help='Run only the runtime dependency audit')
    parser.add_argument('--audit-python', default=sys.executable, help='Python executable with isolated audit tools')
    args = parser.parse_args()
    django_status = 0 if args.audit else django_checks()
    audit_status = 0 if args.django else audit(args.audit_python)
    return django_status or audit_status


if __name__ == '__main__':
    sys.exit(main())
