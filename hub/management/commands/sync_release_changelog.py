from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from hub.changelog_sync import load_manifest, logged_shas, sync_release
from hub.models import Changelog
from hub.release_changelog import (
    ASSET_DIR,
    EVIDENCE_POLICY,
    MANIFEST_PATH,
    ManifestError,
    curated_manifests,
    missing_comparisons,
)


# Only these verified deployment boundaries can create an absent historical entry.
RECOVERY_RELEASES = {
    "v61.1": "790458add754fed740bec188a8d1254bc2559cc1",
    "v61.2": "f00b0b3a110021a8efe4485b626916355c75f985",
    "v61.3": "70dbec4222edd52564f7182432e9c04f11db2df0",
    "v61.4": "063a828a73adf51821c87b4f887872cc481839b0",
    "v61.5": "2cd54e9f2fbc2d58f258ba9e4b76923d6b4be85b",
    "v61.6": "51e938b06d784ba29361f6948e30a27ca08bea62",
    "v61.8": "003f42ce8beb718b631b2139711aa2fa75fde307",
}


class Command(BaseCommand):
    help = "Log release commits and restore packaged screenshot evidence for existing releases."

    def add_arguments(self, parser):
        parser.add_argument("--manifest", default=str(MANIFEST_PATH), help="Path to the release manifest JSON.")
        parser.add_argument("--require-published", nargs=2, metavar=("VERSION", "REVISION"),
                            help="Require the exact deployed release to be visible in Notifications after sync.")

    def handle(self, *args, **options):
        path = Path(options["manifest"])
        try:
            manifest = load_manifest(path)
            expected = options["require_published"]
            if expected and (not manifest or [manifest["version"], manifest["revision"]] != list(expected)
                             or manifest.get("evidence_policy") != EVIDENCE_POLICY or not manifest["commits"]):
                raise CommandError("Missing or mismatched all-changes manifest for the deployed release.")
            # Recover history before first insertion, but don't rewrite earlier releases on a retry.
            retry = bool(expected and Changelog.objects.filter(release_sha=manifest['revision']).exists())
            if retry:
                unlogged = {item['sha'] for item in manifest['commits']} - logged_shas()
                if unlogged:
                    missing = ', '.join(sorted(sha[:12] for sha in unlogged))
                    raise CommandError(f"{manifest['version']}: unlogged release changes: {missing}.")
            packaged = [] if retry else curated_manifests(ASSET_DIR)
            history = {(item["sha"], item.get("parent_sha")) for item in manifest["commits"]} if manifest else set()
            for notes in packaged:
                version = notes["version"]
                if Changelog.objects.filter(release_sha=notes["revision"], new_version=version).exists():
                    updated = sync_release(notes)
                    if updated is not None:
                        self.stdout.write(f"Updated screenshot evidence for {version}.")
                        from hub.changelog_views import published_changelogs
                        visible = published_changelogs().filter(pk=updated.pk).exists()
                        self.stdout.write(f"Notifications visibility for {version}: {visible}.")
                elif (
                    RECOVERY_RELEASES.get(version) == notes["revision"]
                    and notes.get("evidence_policy") == EVIDENCE_POLICY
                    and notes["commits"]
                    and all((item["sha"], item.get("parent_sha")) in history for item in notes["commits"])
                    and not missing_comparisons(notes["commits"], require_all=True)
                    and not Changelog.objects.filter(new_version=version).exists()
                ):
                    if sync_release(notes, previous_version=f"v61.{int(version[-1]) - 1}") is not None:
                        self.stdout.write(f"Restored missing release {version}.")
        except ManifestError as exc:
            raise CommandError(f"Invalid release manifest: {exc}") from None
        if manifest is None:
            self.stdout.write(f"No release manifest at {path}; nothing to sync.")
            return
        try:
            existed = Changelog.objects.filter(release_sha=manifest["revision"]).exists()
            entry = sync_release(manifest, enrich_history=not retry)
        except ManifestError as exc:
            raise CommandError(f"Invalid release manifest: {exc}") from None
        if entry is None:
            self.stdout.write(f"Nothing new to log for {manifest['version']}.")
        else:
            count = len(entry.changes["commits"])
            action = "Updated" if existed else "Logged"
            self.stdout.write(f"{action} {count} change(s) for {manifest['version']}.")
            if entry.missing_comparisons:
                intent = "will publish automatically when complete" if entry.publish_when_ready else "automatic publication is held"
                self.stdout.write(
                    f"Saved as draft: {len(entry.missing_comparisons)} change(s) need before/after screenshots; {intent}. "
                    "Review capture errors or add evidence in Management > Changelogs."
                )
        if expected:
            self.require_publication(manifest)

    def require_publication(self, manifest):
        version, revision = manifest['version'], manifest['revision']
        # An idempotent sync returns None. Check the saved release, including any manual repairs or holds.
        entry = Changelog.objects.filter(release_sha=revision, new_version=version).first()
        if not entry or not entry.requires_all_evidence:
            raise CommandError(f"{version}: no matching all-changes release found.")
        commits = entry.changes.get("commits")
        parents = {item['sha']: item.get('parent_sha') for item in manifest['commits']}
        if not isinstance(commits, list) or not commits or not all(
            isinstance(item, dict) and item.get('sha') in parents and item.get('parent_sha') == parents[item['sha']]
            for item in commits
        ):
            raise CommandError(f"{version}: invalid saved release changes.")
        storage = Changelog._meta.get_field('before_image').storage
        pending = [item['sha'][:12] for item in commits if missing_comparisons([item], require_all=True) or any(
            not storage.exists(pair[field]) for pair in item['comparisons'] for field in ('before_image', 'after_image')
        )]
        if pending:
            raise CommandError(f"{version}: missing evidence for {', '.join(pending)}. Repair in Management > Changelogs.")
        if not entry.is_published or entry.release_date > timezone.localdate():
            raise CommandError(f"{version}: publication is held or scheduled. Review Management > Changelogs.")
        self.stdout.write(f"Verified publication of {version} ({revision}).")
