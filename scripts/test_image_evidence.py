import json
import tempfile
import unittest
from pathlib import Path

import dependency_policy
import image_evidence as evidence


class ImageEvidenceTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.context = dict(IMAGE_NAME='example/app', RELEASE_VERSION='v60.0', RELEASE_SHA='a' * 40,
                            RELEASE_DIGEST='sha256:' + 'b' * 64, GITHUB_RUN_ID='333', GITHUB_RUN_ATTEMPT='1',
                            UPSTREAM_RUN_ID='123', UPSTREAM_RUN_ATTEMPT='2', GITHUB_REPOSITORY='example/repo')
        self.image_id = 'sha256:' + 'c' * 64
        self.sbom = self.root / 'release-sbom.spdx.json'
        self.sbom.write_text(json.dumps({'spdxVersion': 'SPDX-2.3', 'packages': [{'name': 'fixture'}]}))
        (self.root / 'release-trivy.sarif').write_text(json.dumps({'version': '2.1.0', 'runs': [{'results': []}]}))
        self.policy_file = self.root / 'dependency-policy.json'
        self.policy = dependency_policy.coverage(Path(__file__).resolve().parents[1], 'success')
        self.policy_file.write_text(json.dumps(self.policy), encoding='utf-8')

    def test_policy_must_match_current_lock_hashes(self):
        self.policy['runtime']['sha256'] = '0' * 64
        self.policy_file.write_text(json.dumps(self.policy), encoding='utf-8')
        with self.assertRaises(ValueError):
            evidence.bind(self.root, self.context, self.image_id, self.image_id)

    def test_recheck_downloaded_bundle_against_job_output(self):
        checksum = evidence.bind(self.root, self.context, self.image_id, self.image_id)
        evidence.verify(self.root, self.context, checksum)
        for key, value in [('RELEASE_DIGEST', 'sha256:' + 'd' * 64), ('GITHUB_RUN_ATTEMPT', '2'),
                           ('RELEASE_SHA', 'b' * 40), ('UPSTREAM_RUN_ID', '124')]:
            with self.subTest(field=key), self.assertRaises(ValueError):
                evidence.verify(self.root, dict(self.context, **{key: value}), checksum)
        with self.assertRaises(ValueError):
            evidence.verify(self.root, self.context, '0' * 64)
        self.sbom.write_text('{"spdxVersion":"SPDX-2.3","packages":[{"name":"changed"}]}')
        with self.assertRaises(ValueError):
            evidence.verify(self.root, self.context, checksum)

    def test_mismatched_registry_config_or_incomplete_reports_cannot_be_bound(self):
        with self.assertRaises(ValueError):
            evidence.bind(self.root, self.context, self.image_id, 'sha256:' + 'd' * 64)
        self.sbom.write_text('{}')
        with self.assertRaises(ValueError):
            evidence.bind(self.root, self.context, self.image_id, self.image_id)
        self.sbom.unlink()
        with self.assertRaises(FileNotFoundError):
            evidence.bind(self.root, self.context, self.image_id, self.image_id)
