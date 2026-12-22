"""One-day risk acceptance for RequestHub #185, not a patched dependency."""

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import urlopen

CVE = 'CVE-2026-137940'
GHSA = 'GHSA-rr9w-vmjp-9cg9'
LOCK_SHA = '16126dfca816da95c2dd2c746cb92c946091c6ec406b1f175523a84252ee52a2'
EXPIRES = datetime(2026, 12, 23, 10, 31, tzinfo=timezone.utc)


def check_advisories():
    with urlopen(f'https://api.github.com/advisories/{GHSA}', timeout=15) as response:
        advisory = json.load(response)
    with urlopen('https://pypi.org/pypi/pillow/13.0.0/json', timeout=15) as response:
        package = json.load(response)
    vulnerability, = advisory['vulnerabilities']
    finding, = package['vulnerabilities']
    if (advisory['cve_id'] != CVE or advisory['withdrawn_at'] is not None
            or vulnerability['package'] != {'ecosystem': 'pip', 'name': 'pillow'}
            or vulnerability['first_patched_version'] is not None
            or finding['id'] != GHSA or CVE not in finding['aliases']
            or finding['withdrawn'] is not None or finding['fixed_in'] != []):
        raise ValueError('Pillow advisory changed; review the patch before releasing')


def require_active(digest):
    if digest != LOCK_SHA or datetime.now(timezone.utc) >= EXPIRES:
        raise ValueError('Pillow exception expired or runtime lock changed')
    check_advisories()
    print(f'::warning::Unpatched Pillow 13.0.0 {CVE}; exception expires {EXPIRES.isoformat()}', file=sys.stderr)


def evaluate(report, code, digest):
    findings = [(dep['name'], dep['version'], vuln) for dep in report['dependencies'] for vuln in dep['vulns']]
    if code == 0 and not findings and report['dependencies']:
        return 'passed'
    for name, version, vuln in findings:
        print(name, version, vuln['id'], file=sys.stderr)
    if code != 1 or len(findings) != 1:
        raise ValueError('Runtime audit failed outside the approved exception')
    name, version, vuln = findings[0]
    if (name, version, vuln['id'], vuln['fix_versions']) != ('pillow', '13.0.0', CVE, []):
        raise ValueError('Unexpected finding or available fix')
    require_active(digest)
    return 'exception'


if __name__ == '__main__':
    lock = Path('requirements-lock.txt')
    audit = subprocess.run(['pip-audit', '--strict', '--require-hashes', '-r', str(lock), '--format', 'json'],
                           stdout=subprocess.PIPE)
    result = evaluate(json.loads(audit.stdout), audit.returncode, hashlib.sha256(lock.read_bytes()).hexdigest())
    if result == 'exception' and os.environ.get('ACCEPT_PILLOW') != 'true':
        sys.exit('Pillow exception is restricted to PR #185 and its master merge')
    print(f'policy={result}')
