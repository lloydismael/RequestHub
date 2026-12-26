"""Check dependency resolution, database-free Django regressions and the strict runtime audit."""

import argparse
import json
import os
from pathlib import Path
import re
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


def check_lock(source, lock):
    # Fresh setup-python has pip but no standalone packaging or pip-tools.
    from pip._vendor.packaging.requirements import InvalidRequirement, Requirement
    from pip._vendor.packaging.utils import canonicalize_name
    from pip._vendor.packaging.version import Version

    pins = {}
    text = (ROOT / lock).read_text(encoding='utf-8')
    # Only fold pip-compile hash continuations; don't pass directives or URLs to pip.
    for line in re.sub(r'\\\n[ \t]+(?=--hash=)', ' ', text).splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        pin = re.fullmatch(r'([a-zA-Z0-9][\w.-]*)==([\w.!+-]+)(?:[ \t]+--hash=sha256:[a-fA-F0-9]{64})+',
                           line, re.ASCII)
        if not pin:
            raise ValueError(f'{lock}: expected only exact package==version pins with SHA-256 hashes.')
        name = canonicalize_name(pin[1])
        if name in pins:
            raise ValueError(f'{lock}: duplicate pin for {name}.')
        pins[name] = Version(pin[2])
    if not pins:
        raise ValueError(f'{lock}: empty lock.')

    inputs = (ROOT / source).read_text(encoding='utf-8').splitlines()
    checked = False
    for number, line in enumerate(inputs, 1):
        line = line.partition('#')[0].strip()
        if not line:
            continue
        try:
            requirement = Requirement(line)
        except InvalidRequirement:
            raise ValueError(f'{source}:{number}: expected a named version constraint.') from None
        if requirement.url or requirement.marker or requirement.extras or not requirement.specifier:
            raise ValueError(f'{source}:{number}: only plain named version constraints are supported.')
        name = canonicalize_name(requirement.name)
        if name not in pins:
            raise ValueError(f'{source}:{number}: {name} is missing from {lock}.')
        if pins[name] not in requirement.specifier:
            raise ValueError(f'{source}:{number}: {requirement} conflicts with {lock}: {name}=={pins[name]}.')
        checked = True
    if not checked:
        raise ValueError(f'{source}: no direct dependencies.')


def resolve():
    pairs = [('requirements.txt', 'requirements-lock.txt'), ('requirements-ci.in', 'requirements-ci.txt')]
    if sys.platform == 'win32':
        pairs.append(('requirements-windows.in', 'requirements-windows.txt'))
    command = [sys.executable, '-m', 'pip', 'install', '--isolated', '--disable-pip-version-check', '--no-input',
               '--dry-run', '--ignore-installed', '--require-hashes', '--only-binary=:all:']
    try:
        for source, lock in pairs:
            check_lock(source, lock)
            command.extend(['-r', lock])
        if not subprocess.run(command, cwd=ROOT).returncode:
            return 0
        detail = 'Check pip diagnostics for conflicting dependencies, missing wheels, hash errors or index failures.'
    except (ImportError, OSError, ValueError) as exc:
        detail = str(exc)
    return report_failure(f'Dependency resolution failed for {", ".join(lock for _, lock in pairs)}.\n{detail}\n'
                          'Check Python 3.12 and pip. Regenerate affected locks together per docs/ci-workflow-testing.md.\n'
                          'Reproduce: python scripts/pr_preflight.py --resolve')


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
    group.add_argument('--resolve', action='store_true', help='Check inputs and dry-run the hashed runtime and CI locks')
    parser.add_argument('--audit-python', default=sys.executable, help='Python executable with isolated audit tools')
    args = parser.parse_args()
    if args.resolve:
        return resolve()
    django_status = 0 if args.audit else django_checks()
    audit_status = 0 if args.django else audit(args.audit_python)
    return django_status or audit_status


if __name__ == '__main__':
    sys.exit(main())
