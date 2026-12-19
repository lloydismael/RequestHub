"""Synthetic integration coverage for per-change changelog evidence replacement (Q9)."""

from copy import deepcopy
from io import BytesIO

from PIL import Image

from accounts.models import StoredFile
from hub.release_changelog import EVIDENCE_POLICY, capture_metadata, comparison_kind
from hub.test_changelog_quarantine import ComparisonFixture, screenshot


class ComparisonReplacementTests(ComparisonFixture):
    release_sha = "a" * 40
    parent_sha = "1" * 40
    change_sha = "b" * 40

    def pair(self, title="Request composer", *, before_revision=None, after_revision=None, **overrides):
        data = {
            "title": title,
            "before_text": "Updates used a plain text field.",
            "after_text": "The composer now suggests eligible people to mention.",
            "before_image": "changelogs/automatic-before.png",
            "after_image": "changelogs/automatic-after.png",
            "before_revision": before_revision or self.parent_sha,
            "after_revision": after_revision or self.change_sha,
            "capture_note": "Packaged automatic ui capture, recipe composer. Exact Git snapshots.",
            "evidence_kind": "ui",
        }
        data.update(overrides)
        return data

    def target_change(self, pair=None):
        return {
            "sha": self.change_sha,
            "parent_sha": self.parent_sha,
            "type": "improved",
            "title": "Mention-aware updates",
            "requires_comparison": True,
            "before_text": "People could not be mentioned in an update.",
            "after_text": "Eligible stakeholders can be mentioned and notified.",
            "comparisons": [self.pair() if pair is None else pair],
        }

    def unrelated_change(self, *, complete=True):
        sha, parent = "c" * 40, self.change_sha
        comparisons = []
        if complete:
            comparisons = [{
                "title": "Release list",
                "before_text": "Every keystroke triggered a refresh.",
                "after_text": "The list settles before refreshing.",
                "before_image": "changelogs/list-before.png",
                "after_image": "changelogs/list-after.png",
                "before_revision": parent,
                "after_revision": sha,
                "capture_note": "Packaged automatic ui capture, recipe release-list. Exact Git snapshots.",
                "evidence_kind": "ui",
            }]
        return {
            "sha": sha,
            "parent_sha": parent,
            "type": "fixed",
            "title": "Release list refresh",
            "requires_comparison": True,
            "before_text": "The list refreshed on every keystroke.",
            "after_text": "The list refreshes once the filter settles.",
            "comparisons": comparisons,
        }

    def configure_entry(self, *, publish_when_ready=True, other_changes=(), target_pair=None):
        self.entry.release_sha = self.release_sha
        self.entry.changes = {
            "evidence_policy": EVIDENCE_POLICY,
            "publish_when_ready": publish_when_ready,
            "commits": [self.target_change(target_pair), *other_changes],
        }
        self.entry.is_published = False
        self.entry.save()
        return self.entry.changes["commits"][0]["comparisons"][0]

    def published_pair(self):
        return self.entry.changes["commits"][0]["comparisons"][0]

    def test_complete_automatic_draft_publishes_only_when_requested(self):
        for intent, expected in ((True, True), (False, False)):
            with self.subTest(publish_when_ready=intent):
                self.configure_entry(publish_when_ready=intent)
                rows = self.submit(commit_index=0, pair_index=0)
                self.ready(*rows)
                self.assertTrue(self.worker.publish(rows[0].receipt()))
                self.entry.refresh_from_db()
                self.assertEqual(self.entry.publish_when_ready, intent)
                self.assertEqual(self.entry.is_published, expected)
                self.assertEqual(self.entry.missing_comparisons, [])
                self.assertNotEqual(
                    self.published_pair()["before_image"], "changelogs/automatic-before.png",
                )

    def test_incomplete_other_change_blocks_automatic_publication(self):
        self.configure_entry(
            publish_when_ready=True, other_changes=[self.unrelated_change(complete=False)],
        )
        rows = self.submit(commit_index=0, pair_index=0)
        self.ready(*rows)
        self.assertTrue(self.worker.publish(rows[0].receipt()))
        self.entry.refresh_from_db()
        self.assertFalse(self.entry.is_published)
        self.assertEqual(self.entry.missing_comparisons, ["Release list refresh"])
        self.assertNotEqual(
            self.published_pair()["before_image"], "changelogs/automatic-before.png",
        )

    def test_replacement_preserves_other_automatic_pairs_and_labels_manual_images(self):
        other = self.unrelated_change()
        observed = deepcopy(other)
        original = deepcopy(self.pair())
        self.configure_entry(publish_when_ready=True, other_changes=[other])
        stored = StoredFile.objects.count()

        rows = self.submit(commit_index=0, pair_index=0)
        self.ready(*rows)
        self.assertTrue(self.worker.publish(rows[0].receipt()))

        self.entry.refresh_from_db()
        commits = self.entry.changes["commits"]
        replaced = commits[0]["comparisons"][0]
        self.assertEqual(commits[1], observed)
        self.assertEqual(replaced["title"], original["title"])
        self.assertEqual(replaced["before_text"], original["before_text"])
        self.assertEqual(replaced["after_text"], original["after_text"])
        self.assertEqual(replaced["before_revision"], self.parent_sha)
        self.assertEqual(replaced["after_revision"], self.change_sha)
        self.assertEqual(capture_metadata(replaced), ("", ""))
        self.assertIn("manually", replaced.get("capture_note", "").lower())
        self.assertEqual(comparison_kind(replaced), "ui")

        for field in ("before_image", "after_image"):
            self.assertTrue(replaced[field].startswith("changelogs/"))
            self.assertNotEqual(replaced[field], original[field])
            media = StoredFile.objects.get(name=replaced[field])
            self.assertEqual(bytes(media.data), screenshot("blue" if field == "before_image" else "green"))
            with Image.open(BytesIO(media.data)) as image:
                image.verify()
        self.assertNotEqual(replaced["before_image"], replaced["after_image"])
        self.assertEqual(StoredFile.objects.count(), stored + 2)
        self.assertTrue(self.entry.is_published)

    def test_change_revision_mismatch_is_refused(self):
        for revision in ("2" * 40, "not-a-revision"):
            with self.subTest(revision=revision):
                self.configure_entry(target_pair=self.pair(before_revision=revision))
                stored = StoredFile.objects.count()
                response = self.put(commit_index=0, pair_index=0)
                self.assertEqual(response.status_code, 400)
                self.entry.refresh_from_db()
                pair = self.published_pair()
                self.assertEqual(pair["before_revision"], revision)
                self.assertEqual(pair["before_image"], "changelogs/automatic-before.png")
                self.assertEqual(pair["after_image"], "changelogs/automatic-after.png")
                self.assertFalse(self.entry.is_published)
                self.assertEqual(StoredFile.objects.count(), stored)

    def test_target_edit_while_pending_prevents_overwrite(self):
        self.configure_entry(publish_when_ready=True)
        stored = StoredFile.objects.count()
        rows = self.submit(commit_index=0, pair_index=0)
        self.ready(*rows)

        self.entry.refresh_from_db()
        item = self.entry.changes["commits"][0]
        item["title"] = "Edited change title"
        item["comparisons"][0]["after_text"] = "Edited while the upload was pending."
        self.entry.save()

        self.assertFalse(self.worker.publish(rows[0].receipt()))

        self.entry.refresh_from_db()
        pair = self.published_pair()
        self.assertEqual(self.entry.changes["commits"][0]["title"], "Edited change title")
        self.assertEqual(pair["after_text"], "Edited while the upload was pending.")
        self.assertEqual(pair["before_image"], "changelogs/automatic-before.png")
        self.assertEqual(pair["after_image"], "changelogs/automatic-after.png")
        self.assertFalse(self.entry.is_published)
        self.assertEqual(StoredFile.objects.count(), stored)
