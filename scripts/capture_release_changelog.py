"""Capture declared change evidence without using the running application."""

import argparse
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
from copy import deepcopy
from fnmatch import fnmatchcase
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from hub.release_changelog import (
    EVIDENCE_POLICY,
    MANIFEST_PATH,
    MAX_COMPARISONS,
    SHA_RE,
    TEXT_MAX,
    build_manifest,
    missing_comparisons,
    repository_report_only,
    validate_manifest,
)

LOGGER = logging.getLogger(__name__)
RECIPES_PATH = ROOT / "hub" / "changelog_capture_recipes.json"
ORIGIN = "http://changelog.capture.invalid"
SWIFTSHADER_ARGS = ("--use-angle=swiftshader", "--enable-unsafe-swiftshader")
VENDOR_ASSETS = {
    "https://cdn.jsdelivr.net/npm/bootstrap@5.3.2/dist/css/bootstrap.min.css": "bootstrap.min.css",
    "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.1/font/bootstrap-icons.css": "bootstrap-icons.css",
    "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.1/font/fonts/bootstrap-icons.woff2": "bootstrap-icons.woff2",
    "https://cdn.jsdelivr.net/npm/bootstrap-icons@1.11.1/font/fonts/bootstrap-icons.woff": "bootstrap-icons.woff",
}
VENDOR_HASHES = {
    "bootstrap.min.css": "3017df4a76db5f01c2b99b603d88b03106df13bcfe18e67b7c13c2341d3a67df",
    "bootstrap-icons.css": "bb6fd8cd85394cb367e8ac58e47292f2d68eb288fa12fab68e65430a5ddfce48",
    "bootstrap-icons.woff2": "bacd70afda7da1deac2bbd49b5717a4dd133bcd59c379525d705b8492f678e95",
    "bootstrap-icons.woff": "4d4572ef314e1b734cdd6485f913b0396d81bedf4d216a47cfde0cdf32a9316e",
}


class CaptureError(ValueError):
    pass


class MissingUIRecipe(CaptureError):
    pass


class CaptureFailures(list):
    def __init__(self):
        super().__init__()
        self.shas = set()
        self.retryable = False

    def record(self, item, error):
        item.pop("comparisons", None)
        item["capture_error"] = str(error)
        if not isinstance(error, MissingUIRecipe):
            self.retryable = True
        if item["sha"] not in self.shas:
            self.append(f"{item['sha'][:12]}: {error}")
            self.shas.add(item["sha"])
        LOGGER.error("Capture failed for %s: %s", item["sha"], error)


def safe_relative(value):
    if not isinstance(value, str) or not value or "\\" in value:
        raise CaptureError("Capture paths must be repository-relative.")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {".", ".."} or ":" in part for part in value.split("/")):
        raise CaptureError("Capture paths must stay inside the repository.")
    if any(part.startswith(".env") or part in {".git", ".azure", ".ssh"} for part in path.parts):
        raise CaptureError("Private configuration cannot be captured.")
    if path.suffix.lower() in {".pem", ".key", ".pfx", ".p12"}:
        raise CaptureError("Credentials cannot be captured.")
    return path


def load_recipes(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as error:
        raise CaptureError("Capture recipe configuration cannot be read.") from error
    if not isinstance(data, dict) or type(data.get("schema")) is not int or data["schema"] != 1 or not isinstance(data.get("recipes"), list):
        raise CaptureError("Capture recipes require schema 1 and a recipe list.")
    identifiers = set()
    for recipe in data["recipes"]:
        if not isinstance(recipe, dict) or not isinstance(recipe.get("id"), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", recipe["id"]):
            raise CaptureError("Each capture recipe needs a valid identifier.")
        if recipe["id"] in identifiers:
            raise CaptureError("Capture recipe identifiers must be unique.")
        identifiers.add(recipe["id"])
        commit = recipe.get("commit")
        paths = recipe.get("paths", [])
        if commit is not None and (not isinstance(commit, str) or not SHA_RE.fullmatch(commit)):
            raise CaptureError("Capture recipe commit must be a full Git SHA.")
        if not isinstance(paths, list) or (not commit and not paths):
            raise CaptureError("A capture recipe must declare a commit or affected paths.")
        for pattern in paths:
            safe_relative(pattern)
        scenes = recipe.get("scenes")
        if not isinstance(scenes, list) or not 1 <= len(scenes) <= MAX_COMPARISONS:
            raise CaptureError("A recipe requires between 1 and 20 scenes.")
        for scene in scenes:
            if not isinstance(scene, dict) or scene.get("kind") not in {"ui", "document", "report"}:
                raise CaptureError("Unsupported capture scene kind.")
            for field in ("title", "before_text", "after_text"):
                value = scene.get(field)
                if not isinstance(value, str) or not value.strip() or len(value) > (200 if field == "title" else TEXT_MAX):
                    raise CaptureError("Capture scenes need bounded titles and before/after descriptions.")
            if scene["kind"] == "document":
                source = safe_relative(scene.get("path"))
                if source.suffix.lower() not in {".md", ".txt", ".rst"} or not isinstance(scene.get("heading"), str) or not scene["heading"].strip():
                    raise CaptureError("Documentation capture needs a selected text section.")
            elif scene.get("fixture") not in ({
                "login", "seasonal_login", "sign_in_observation", "device_location_offer",
                "profile", "profile_avatar_shortcut", "admin_profile", "changelog",
                "changelog_editor", "changelog_history", "changelog_feed", "management_accounts", "management_monitoring",
                "sqr_tracker", "sqr_editor", "sqr_performance", "request_progress", "christmas_canopy", "christmas_toggle_toast",
                "dashboard_search", "service_overview", "service_picker",
            } if scene["kind"] == "ui" else {"changelog_contract", "repository_change"}):
                raise CaptureError("Unsupported synthetic capture fixture.")
            if scene.get("fixture") == "repository_change" and {"paths", "omitted_files", "revision"} & scene.keys():
                raise CaptureError("Repository report inputs must be derived from the captured change.")
            appearance = scene.get("appearance", "dark")
            if appearance not in {"dark", "light"} or (appearance == "light" and scene.get("fixture") != "seasonal_login"):
                raise CaptureError("Only the seasonal sign-in scene supports a light appearance.")
            viewport = scene.get("viewport", {"width": 1200, "height": 900})
            if not isinstance(viewport, dict) or set(viewport) != {"width", "height"}:
                raise CaptureError("Capture viewport needs width and height.")
            if any(type(viewport[key]) is not int for key in viewport) or not (320 <= viewport["width"] <= 1920 and 240 <= viewport["height"] <= 1600):
                raise CaptureError("Capture viewport is outside supported bounds.")
    return data["recipes"]


def _git(repo, *args):
    result = subprocess.run(["git", "-c", "core.quotePath=false", "-C", str(repo), *args], check=False, capture_output=True)
    if result.returncode:
        LOGGER.error("Historical Git operation failed: %s", result.stderr.decode("utf-8", errors="replace"))
        raise CaptureError("Historical revision could not be read.")
    return result.stdout


def _snapshot(repo, revision, destination):
    archive = _git(repo, "archive", "--format=tar", revision)
    with tarfile.open(fileobj=io.BytesIO(archive)) as source:
        for member in source:
            if not member.isfile():
                continue
            try:
                safe_relative(member.name)
            except CaptureError:
                LOGGER.info("Excluded private or unsafe snapshot member.")
                continue
            source.extract(member, destination, filter="data")


def _asset(root, relative):
    from hub.raster import inspect_image

    path = root.joinpath(*safe_relative(relative).parts).resolve()
    if not path.is_relative_to(root.resolve()):
        raise CaptureError("Screenshot is outside the capture assets.")
    if path.stat().st_size > 5 * 1024 * 1024:
        raise CaptureError("Screenshot exceeds 5 MB.")
    image = inspect_image(path.read_bytes())
    if image.width < 160 or image.height < 80:
        raise CaptureError("Screenshot is not a supported full-size capture.")
    image.verify()
    return path


def _fingerprint(recipe):
    digest = hashlib.sha256(json.dumps(recipe, sort_keys=True).encode("utf-8"))
    for path in (
        Path(__file__), Path(__file__).with_name("changelog_capture_scenes.py"),
        ROOT / "requirements-changelog-capture.txt", ROOT / "requirements-lock.txt",
    ):
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def _cached(item, assets, recipe=None):
    if missing_comparisons([item], require_all=True):
        return False
    if recipe and repository_report_only(item) and any(scene["kind"] == "ui" for scene in recipe["scenes"]):
        return False
    try:
        for pair in item["comparisons"]:
            if pair.get("capture_note", "").startswith("Automatic "):
                if recipe is None:
                    return False
                prefix = f"automatic/{item['sha']}-{_fingerprint(recipe)}/"
                if any(not pair[field].startswith(prefix) for field in ("before_image", "after_image")):
                    return False
            for field in ("before_image", "after_image"):
                _asset(assets, pair[field])
    except ImportError:
        LOGGER.exception("Screenshot validation dependency is unavailable.")
        return False
    except (OSError, CaptureError, ValueError):
        LOGGER.warning("Stored capture assets need regeneration for %s.", item["sha"], exc_info=True)
        return False
    return True


def _public_paths(changed):
    paths = []
    for name in changed:
        try:
            safe_relative(name)
        except CaptureError:
            continue
        paths.append(name)
    return paths


def _with_report_paths(recipe, changed):
    if not any(scene.get("fixture") == "repository_change" for scene in recipe["scenes"]):
        return recipe
    public_paths = _public_paths(changed)
    return {**recipe, "scenes": [
        {**scene, "paths": public_paths, "omitted_files": len(changed) - len(public_paths)}
        if scene.get("fixture") == "repository_change" else scene for scene in recipe["scenes"]
    ]}


def _select_recipe(repo, item, recipes):
    exact = [recipe for recipe in recipes if recipe.get("commit") == item["sha"]]
    if exact:
        if len(exact) != 1:
            raise CaptureError("Ambiguous capture recipes; declare one exact change recipe.")
        if not any(scene.get("fixture") == "repository_change" for scene in exact[0]["scenes"]):
            return exact[0]

    revisions = [item["parent_sha"], item["sha"]] if item.get("parent_sha") else [item["sha"]]
    changed = [name for name in _git(
        repo, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", *revisions,
    ).decode("utf-8").split("\0") if name]
    if exact:
        return _with_report_paths(exact[0], changed)

    by_path = [recipe for recipe in recipes if not recipe.get("commit")]
    screens = [recipe for recipe in by_path if any(scene["kind"] == "ui" for scene in recipe["scenes"])
               and any(fnmatchcase(name, pattern) for name in changed for pattern in recipe["paths"])]
    if screens:
        scenes = [scene for recipe in screens for scene in recipe["scenes"]]
        if len(screens) == 1:
            return _with_report_paths(screens[0], changed)
        if len(scenes) > MAX_COMPARISONS or len({scene["title"] for scene in scenes}) != len(scenes):
            raise CaptureError("Overlapping or too many UI scenes; declare one exact change recipe.")
        return _with_report_paths({"id": "affected-screens", "recipes": [recipe["id"] for recipe in screens], "scenes": scenes}, changed)

    matches = [recipe for recipe in by_path if changed and
               all(any(fnmatchcase(name, pattern) for pattern in recipe["paths"]) for name in changed)]
    if not matches:
        if any(name.startswith(("templates/", "static/css/", "static/js/", "static/hub/")) for name in changed):
            raise MissingUIRecipe(
                "No UI capture recipe covers the changed screens. Add a recipe in "
                "hub/changelog_capture_recipes.json or supply actual before/after screenshots."
            )
        return _with_report_paths({
            "id": "repository-change",
            "scenes": [{
                "kind": "report", "fixture": "repository_change", "title": "Repository change report",
                "before_text": "Verified file presence, sizes and fingerprints at this change's exact first-parent revision.",
                "after_text": "Verified file presence, sizes and fingerprints after this exact change. Source code and private configuration are not displayed.",
            }],
        }, changed)
    if len(matches) != 1:
        raise CaptureError("Ambiguous capture recipes; declare one exact change recipe.")
    return _with_report_paths(matches[0], changed)


def _render(snapshot, scene):
    environment = {
        key: value for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "LANG"}
    }
    environment.update(PYTHONUTF8="1", PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("changelog_capture_scenes.py")), "--snapshot", str(snapshot)],
        check=False,
        input=json.dumps({key: scene[key] for key in ("kind", "fixture", "path", "heading", "paths", "omitted_files", "revision") if key in scene}),
        capture_output=True, text=True, encoding="utf-8", cwd=snapshot, env=environment, timeout=30,
    )
    if result.returncode:
        LOGGER.error("Historical scene rendering failed: %s", result.stderr)
        raise CaptureError("Historical fixture could not render; see capture logs.")
    if not result.stdout.strip():
        raise CaptureError("Historical fixture produced no capture content.")
    return result.stdout


def _enhance_profile_avatar(page, snapshot):
    # Only run the historical form runtime, not the page's other scripts.
    runtime = snapshot / "static" / "hub" / "form_runtime.js"
    if runtime.is_file():
        page.evaluate("""source => {
            (0, eval)(source);
            document.dispatchEvent(new Event('DOMContentLoaded'));
        }""", runtime.read_text(encoding="utf-8"))


def _enhance_christmas_canopy(page, snapshot):
    scripts = snapshot / "static" / "js"
    sources = [(scripts / name).read_text(encoding="utf-8") for name in (
        "christmas-theme.js", "christmas-cord.js", "christmas-canopy.js", "christmas-lights.js",
    ) if (scripts / name).is_file()]
    page.evaluate("""sources => {
        const context = HTMLCanvasElement.prototype.getContext;
        HTMLCanvasElement.prototype.getContext = function (type, options) {
            return context.call(this, type, type === 'webgl2' ? {...options, failIfMajorPerformanceCaveat: false} : options);
        };
        document.body.classList.add('dark-mode');
        document.querySelector('.rh-primary-nav').dataset.navSurface = 'dark';
        document.querySelector('.profile-panel--active')?.classList.remove('profile-panel--active');
        document.querySelector('#profile-panel-themes').classList.add('profile-panel--active');
        document.querySelector('.profile-tab--active')?.classList.remove('profile-tab--active');
        document.querySelector('[data-profile-tab="themes"]').classList.add('profile-tab--active');
        // Paint one frame so a moving glow cannot keep the software renderer busy during capture.
        const frames = [];
        window.requestAnimationFrame = callback => frames.push(callback);
        window.cancelAnimationFrame = id => { delete frames[id - 1]; };
        for (const source of sources) (0, eval)(source);
        const controls = document.getElementById('christmas-controls');
        window.scrollBy({top: controls.getBoundingClientRect().top - 124, behavior: 'instant'});
        frames.slice().forEach(callback => callback(10));
    }""", sources)
    page.locator(".seasonal-lights-overlay").wait_for(state="attached", timeout=6000)
    if (scripts / "christmas-canopy.js").is_file():
        page.locator("canvas.seasonal-canopy-rays").wait_for(state="visible", timeout=10000)


def _enhance_seasonal_login(page, snapshot, appearance="dark"):
    dark = appearance != "light"
    shared_lights = bool(page.locator('script[src^="/static/js/christmas-lights.js"]').count())
    names = ("christmas-cord.js", "christmas-canopy.js", "christmas-lights.js") if shared_lights else ()
    scripts = (snapshot / "static" / "js").resolve()
    sources = []
    for name in (*names, "login-christmas.js"):
        script = (scripts / name).resolve()
        if not script.is_relative_to(snapshot.resolve()) or not script.is_relative_to(scripts) or not script.is_file():
            raise CaptureError("Required seasonal login script is unavailable inside the snapshot.")
        sources.append(script.read_text(encoding="utf-8"))
    # A light-appearance still has to show the snowfall moving, so reduced motion is lifted there too.
    if shared_lights or not dark:
        page.emulate_media(reduced_motion="no-preference")
    # The dark still only needs settled decoration; the light still has to show snow that moved.
    timeline = [10, 20, 30] if dark else [16 + 50 * index for index in range(13)]
    # Don't enable the snapshot's page scripts; only the seasonal renderers below run.
    page.evaluate("""({sources, dark, timeline}) => {
        if (dark) {
            document.documentElement.dataset.theme = 'dark';
            document.documentElement.style.colorScheme = 'dark';
            document.body.classList.add('dark-mode');
            const toggle = document.getElementById('theme-checkbox');
            if (toggle) toggle.checked = true;
            const nav = document.querySelector('.navbar[data-nav-surface]');
            if (nav) nav.dataset.navSurface = nav.dataset.navDefaultSurface = 'dark';
        }
        let seed = 421, id = 0;
        Math.random = () => (seed = Math.imul(1664525, seed) + 1013904223 >>> 0) / 4294967296;
        const frames = new Map();
        window.requestAnimationFrame = callback => { frames.set(++id, callback); return id; };
        window.cancelAnimationFrame = frame => frames.delete(frame);
        const context = HTMLCanvasElement.prototype.getContext;
        HTMLCanvasElement.prototype.getContext = function (type, options) {
            return context.call(this, type, type === 'webgl2' ? {...options, failIfMajorPerformanceCaveat: false} : options);
        };
        for (const source of sources) (0, eval)(source);
        for (const now of timeline) {
            for (const frame of [...frames.keys()]) {
                const callback = frames.get(frame);
                frames.delete(frame);
                callback?.(now);
            }
        }
    }""", {"sources": sources, "dark": dark, "timeline": timeline})
    if not page.locator(".xmas-scene canvas.xmas-snow").is_visible():
        raise CaptureError("The seasonal login snow did not render.")
    if not shared_lights and not page.locator(".xmas-deco-static").count():
        raise CaptureError("The historical seasonal decoration did not render.")
    if shared_lights and page.viewport_size["width"] >= 480:
        # The stored light spill is styled to appear only in the dark appearance.
        selectors = [".login-card canvas.seasonal-canopy-rays"] + ([".xmas-light-spill"] if dark else [])
        for selector in selectors:
            page.locator(selector).wait_for(state="visible", timeout=10000)


class _InlineScripts(HTMLParser):
    """Collect inline <script> bodies with HTML tokenization instead of a tag regex."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.scripts = []
        self._body = None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and not any(name == "src" for name, _ in attrs):
            self._body = []

    def handle_data(self, data):
        if self._body is not None:
            self._body.append(data)

    def handle_endtag(self, tag):
        if tag == "script" and self._body is not None:
            self.scripts.append("".join(self._body))
            self._body = None


def _inline_scripts(document):
    parser = _InlineScripts()
    parser.feed(document)
    parser.close()
    return parser.scripts


def _exercise_christmas_toggle(page, document, snapshot):
    # Keep CSP in place and evaluate only the template's theme switch and its local helper.
    toggle_source = next((source for source in _inline_scripts(document)
                          if "const toggle = document.getElementById('theme-checkbox');" in source), None)
    script = (snapshot / "static" / "js" / "christmas-theme.js").resolve()
    if not toggle_source or not script.is_relative_to(snapshot.resolve()) or not script.is_file():
        raise CaptureError("Required Christmas theme scripts are unavailable inside the snapshot.")
    page.evaluate(toggle_source)
    page.evaluate(script.read_text(encoding="utf-8"))
    root = page.locator("html")
    if root.get_attribute("data-theme") != "light":
        raise CaptureError("The Christmas sign-in did not initialize in light mode.")
    toggle = page.locator('label[for="theme-checkbox"]')
    for _ in range(5):
        toggle.click(timeout=2000)
    if root.get_attribute("data-theme") != "dark":
        raise CaptureError("The Christmas sign-in did not switch to dark mode after five flips.")


def _open_sqr_editor(page, snapshot):
    scripts = snapshot / "static" / "js"
    page.evaluate("""() => {
        const data = {
            viewer: {pk: 1, is_pm: true, is_engineer: false}, options: {},
            schema: {fields: [], tabs: [], stages: [['opportunity', 'Opportunity']]},
            records: [{pk: 1, ref: 'SQR-DEMO-1', account: 'Demo customer', service: 'Synthetic project',
                stage: 'opportunity', attention: [], status: 'reviewed', created_at: '2026-01-01',
                next_step: {title: 'Await customer feedback', tone: 'info'},
                total: '100', values: {proposal_status: 'pending'}, editable: [], perms: {}, urls: {}}]
        };
        document.querySelector('#sqr-proto').hidden = false;
        window.fetch = async () => Response.json(data);
    }""")
    for name in ("sqr-filter-core.js", "sqr-filter-controls.js", "sqr-tracker-prototype.js"):
        page.evaluate((scripts / name).read_text(encoding="utf-8"))
    page.locator("#sqr-proto .sqr-proto__card").click(timeout=5000)
    page.locator(".sqr-proto__ed-title", has_text="Demo customer").wait_for(state="visible", timeout=5000)


def _exercise_search(page, document, snapshot, fixture):
    if fixture == "dashboard_search":
        scripts = [script for script in _inline_scripts(document) if "function runSearch()" in script]
        if len(scripts) != 1:
            raise CaptureError("Expected a single dashboard search initializer.")
        page.evaluate("""() => {
            window.fetch = async () => Response.json({ok: true, html_rows: '', total_count: 2,
                search_query: 'ac', suggestions: [{value: 'Acme Systems', source: 'Account'},
                                                  {value: 'Access review', source: 'Teams topic'}]});
        }""")
        page.evaluate(scripts[0])
        page.evaluate("document.dispatchEvent(new Event('DOMContentLoaded'))")
        field = page.locator("#dashboard-request-search")
        field.fill("ac", timeout=5000)
        page.wait_for_url(lambda url: "q=ac" in url, timeout=5000)
        if page.locator("#dashboard-suggestions").count():
            page.locator("#dashboard-suggestions [role=option]").first.wait_for(timeout=5000)
            field.press("ArrowDown")
    else:
        page.locator("#request-details > summary").click(timeout=5000)
        page.evaluate((snapshot / "static/js/request-service.js").read_text(encoding="utf-8"))
        field = page.locator(".rmf-service [role=combobox]")
        field.fill("Metro", timeout=5000)
        page.locator("#service-options [role=option]").first.wait_for(timeout=5000)
    field.evaluate("element => element.scrollIntoView({block: 'center'})")


def _screenshot(browser, snapshot, scene, output, vendor_dir):
    document = _render(snapshot, scene) + (
        "<style>*,*::before,*::after{animation:none!important;transition:none!important}"
        ".lg-enter{opacity:1!important;transform:none!important}</style>"
    )
    fixture = scene.get("fixture")
    if fixture in {
        "profile_avatar_shortcut", "admin_profile", "changelog", "changelog_editor", "changelog_history",
        "changelog_feed", "management_monitoring", "management_accounts", "request_progress",
    }:
        document += "<style>.navbar{position:static!important}</style>"
    failed_resources = []
    context = browser.new_context(
        viewport=scene.get("viewport", {"width": 1200, "height": 900}),
        # Chromium won't composite scripted canvases with JS disabled. The CSP
        # below still blocks page scripts; only the selected renderers are evaluated.
        java_script_enabled=fixture in {
            "profile_avatar_shortcut", "christmas_canopy", "seasonal_login", "christmas_toggle_toast", "sqr_editor",
            "dashboard_search", "service_picker",
        },
        reduced_motion="no-preference" if fixture == "christmas_canopy" else "reduce",
        service_workers="block",
    )
    try:
        def serve(route):
            request_url = urlsplit(route.request.url)
            normalized = f"{request_url.scheme}://{request_url.netloc}{request_url.path}"
            if route.request.url.rstrip("/") == ORIGIN:
                route.fulfill(
                    status=200, content_type="text/html", body=document,
                    headers={"Content-Security-Policy": "script-src 'none'; connect-src 'none'; frame-src 'none'"},
                )
                return
            if normalized in VENDOR_ASSETS:
                path = (vendor_dir / VENDOR_ASSETS[normalized]).resolve()
                if not path.is_relative_to(vendor_dir.resolve()):
                    failed_resources.append("invalid vendor resource")
                    route.abort()
                    return
            elif f"{request_url.scheme}://{request_url.netloc}" == ORIGIN and request_url.path.startswith("/static/"):
                try:
                    relative = safe_relative(unquote(request_url.path[len("/static/"):]))
                    path = snapshot.joinpath("static", *relative.parts).resolve()
                    if not path.is_relative_to((snapshot / "static").resolve()):
                        raise CaptureError("Capture resource escaped the snapshot.")
                except CaptureError:
                    failed_resources.append("invalid local resource")
                    route.abort()
                    return
            else:
                failed_resources.append("external resource blocked")
                route.abort()
                return
            if not path.is_file():
                failed_resources.append("required capture resource missing")
                route.abort()
                return
            if normalized in VENDOR_ASSETS and hashlib.sha256(path.read_bytes()).hexdigest() != VENDOR_HASHES[path.name]:
                failed_resources.append("vendor integrity check failed")
                route.abort()
                return
            route.fulfill(path=str(path), content_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream")

        context.route("**/*", serve)
        page = context.new_page()
        page.goto(ORIGIN, wait_until="networkidle", timeout=15000)
        if fixture in {"dashboard_search", "service_picker"} and not failed_resources:
            _exercise_search(page, document, snapshot, fixture)
        if fixture == "sqr_editor" and not failed_resources:
            _open_sqr_editor(page, snapshot)
        if fixture == "seasonal_login" and not failed_resources:
            _enhance_seasonal_login(page, snapshot, scene.get("appearance", "dark"))
        if failed_resources:
            raise CaptureError("Capture resources are unavailable or external traffic was blocked.")
        if fixture == "profile_avatar_shortcut":
            _enhance_profile_avatar(page, snapshot)
        if fixture in {"christmas_canopy", "christmas_toggle_toast"}:
            if fixture == "christmas_canopy":
                _enhance_christmas_canopy(page, snapshot)
            else:
                _exercise_christmas_toggle(page, document, snapshot)
            if failed_resources:
                raise CaptureError("Capture resources are unavailable or external traffic was blocked.")
            page.screenshot(path=str(output), animations="disabled", timeout=15000)
            return
        if fixture == "service_overview":
            page.locator(".rmf-overview").screenshot(path=str(output), animations="disabled", timeout=5000)
            return
        if fixture in {"device_location_offer", "dashboard_search", "service_picker"}:
            page.screenshot(path=str(output), animations="disabled", timeout=15000)
            return
        if fixture == "management_accounts":
            # The old no-script page can be thousands of pixels tall.
            page.locator("#accounts-pane").wait_for(state="visible")
            page.screenshot(path=str(output), animations="disabled", timeout=15000)
            return
        selector = {
            "login": ".login-hero", "seasonal_login": ".login-hero", "sign_in_observation": ".login-card",
            "profile": "#profile-panel-avatar .profile-card, .profile-avatar-block",
            "profile_avatar_shortcut": ".profile-hero",
            "admin_profile": ".settings-admin-wrap",
            "changelog": ".cl-entry", "changelog_editor": ".cl-editor",
            "changelog_history": ".cl-history-entry", "changelog_feed": ".cl-technical-evidence",
            "management_monitoring": "main", "sqr_tracker": "#sqr-proto", "sqr_editor": ".sqr-proto__ed-head",
            "sqr_performance": "#sqr-performance-dashboard", "request_progress": ".rmf-progress-card",
        }.get(fixture, "body")
        component = page.locator(selector)
        # Native disclosures work with page scripts disabled at both revisions.
        if fixture == "changelog_history":
            component.locator("details > summary").first.click()
        elif fixture == "changelog_feed":
            component.locator(":scope > summary").click()
            component.locator("details > summary").first.click()
        # Software WebGL can take longer to stabilize on the first desktop frame.
        timeout = 60000 if fixture == "seasonal_login" else 15000
        component.screenshot(path=str(output), animations="disabled", timeout=timeout)
    finally:
        context.close()


def _capture_note(recipe, scene):
    fixture = scene.get("fixture")
    note = (
        f"Automatic {scene['kind']} capture, recipe {recipe['id']}. "
        "Exact Git snapshots; synthetic fixtures; external traffic blocked."
    )
    if fixture == "seasonal_login":
        note += (" Only the seasonal decoration scripts rendered the light appearance,"
                 " where the snowfall advanced past its first frame."
                 if scene.get("appearance") == "light"
                 else " Only the seasonal decoration scripts rendered a fixed dark-mode frame.")
    elif fixture == "sqr_editor":
        note += " Historical SQR scripts opened the same synthetic record in the editor."
    elif fixture == "sign_in_observation":
        note += " Simulated F5 observer configuration with page scripts disabled. No IP lookup was performed."
    elif fixture == "device_location_offer":
        note += " Simulated an eligible sign-in with page scripts disabled. No location was requested."
    elif fixture == "profile_avatar_shortcut":
        note += " Only the historical form runtime updated the profile labels."
    elif fixture == "christmas_canopy":
        note += " Only the historical theme and navbar scripts rendered the lights. The still does not show animation."
    elif fixture == "christmas_toggle_toast":
        note += " The historical theme switch and its Christmas helper ran for five flips with reduced motion. Other scripts were blocked."
    else:
        note += " Page scripts disabled."
    if fixture == "repository_change":
        note += " Repository change report; not a UI screenshot. No source code or live data is displayed."
    return note


def _capture_change(browser, repo, item, recipe, assets, vendor_dir):
    parents = _git(repo, "rev-list", "--parents", "-n", "1", item["sha"]).decode("ascii").split()
    if len(parents) < 2:
        raise CaptureError("This change has no parent revision to capture.")
    if item.get("parent_sha") != parents[1]:
        raise CaptureError("Declared before revision does not match the change's first parent.")
    fingerprint = _fingerprint(recipe)
    relative = f"automatic/{item['sha']}-{fingerprint}"
    directory = assets.joinpath(*relative.split("/"))
    if not directory.resolve().is_relative_to(assets.resolve()):
        raise CaptureError("Capture output escaped the asset directory.")
    directory.mkdir(parents=True, exist_ok=True)
    pairs = []
    outputs = []
    observable = False
    visual_observable = False
    complete = False
    from hub.raster import inspect_image

    try:
        with tempfile.TemporaryDirectory(prefix="request-hub-capture-") as temporary:
            before = Path(temporary) / "before"
            after = Path(temporary) / "after"
            before.mkdir()
            after.mkdir()
            _snapshot(repo, parents[1], before)
            _snapshot(repo, item["sha"], after)
            for index, scene in enumerate(recipe["scenes"]):
                names = (f"before-{index}.png", f"after-{index}.png")
                for snapshot, name, revision in zip((before, after), names, (parents[1], item["sha"])):
                    output = directory / name
                    outputs.append(output)
                    _screenshot(browser, snapshot, {**scene, "revision": revision}, output, vendor_dir)
                    _asset(assets, f"{relative}/{name}")
                before_image, after_image = (inspect_image((directory / name).read_bytes()) for name in names)
                changed = before_image.size != after_image.size or before_image.pixels() != after_image.pixels()
                observable |= changed
                if not changed and scene["kind"] == "ui":
                    for name in names:
                        (directory / name).unlink()
                    continue
                visual_observable |= scene["kind"] == "ui"
                pairs.append({
                    "title": scene["title"], "before_text": scene["before_text"], "after_text": scene["after_text"],
                    "evidence_kind": scene["kind"],
                    "before_image": f"{relative}/{names[0]}", "after_image": f"{relative}/{names[1]}",
                    "before_revision": parents[1], "after_revision": item["sha"],
                    "capture_note": _capture_note(recipe, scene),
                })
        if not observable or (not visual_observable and any(scene["kind"] == "ui" for scene in recipe["scenes"])):
            raise CaptureError("Configured scenes show no observable change; choose relevant evidence.")
        complete = True
    finally:
        if not complete:
            for output in outputs:
                output.unlink(missing_ok=True)
    item["comparisons"] = pairs
    item.pop("capture_error", None)


def _write_manifest(path, data):
    """Validate and atomically replace the manifest so interrupted runs keep completed evidence."""
    validated = validate_manifest(data)
    temporary = Path(path).with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(validated, ensure_ascii=False, indent=2) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    temporary.replace(path)


def _capture_assets(repo):
    assets = repo / "hub" / "changelog_assets"
    if not assets.resolve().is_relative_to(repo):
        raise CaptureError("Capture assets must stay inside the repository.")
    return assets


def _pending_recipe(repo, item, recipes, assets):
    cached = _cached(item, assets)
    if cached and not repository_report_only(item):
        return None
    try:
        recipe = _select_recipe(repo, item, recipes)
    except CaptureError:
        if cached:  # Keep a verified packaged report when no replacement can be selected.
            return None
        raise
    return None if _cached(item, assets, recipe) else recipe


def check_coverage(repo, recipes_path, base):
    if not SHA_RE.fullmatch(base):
        raise CaptureError("Coverage requires a full base commit SHA.")
    repo = Path(repo).resolve()
    assets = _capture_assets(repo)
    recipes = load_recipes(recipes_path)
    manifest = build_manifest("next", "HEAD", repo, baseline=base)
    for item in manifest["commits"]:
        try:
            _pending_recipe(repo, item, recipes, assets)
        except CaptureError as error:
            print(f"::warning::{item['sha'][:12]}: {error}")
    print(f"Checked UI capture recipe coverage for {len(manifest['commits'])} change(s).")


def capture_manifest(manifest, repo, recipes_path, *, vendor_dir=None, failure=None, save=None):
    result = deepcopy(validate_manifest(manifest))
    if result.get("evidence_policy") != EVIDENCE_POLICY:
        raise CaptureError("Generate a current all-changes manifest before capturing evidence.")
    repo = Path(repo).resolve()
    assets = _capture_assets(repo)
    vendor_dir = Path(vendor_dir) if vendor_dir else repo / ".changelog-capture-vendor"
    failures = CaptureFailures()
    pending = []

    try:
        if failure:
            raise CaptureError(failure)
        recipes = load_recipes(recipes_path)
    except CaptureError as error:
        LOGGER.exception("Capture setup or configuration is unavailable.")
        for item in result["commits"]:
            if not _cached(item, assets):
                failures.record(item, error)
        return validate_manifest(result), failures

    for item in result["commits"]:
        try:
            recipe = _pending_recipe(repo, item, recipes, assets)
            if recipe is not None:
                pending.append((item, recipe))
        except CaptureError as error:
            failures.record(item, error)
    if not pending:
        return validate_manifest(result), failures
    try:
        from playwright.sync_api import Error as BrowserError
        from playwright.sync_api import sync_playwright
    except ImportError:
        LOGGER.exception("Playwright capture dependency is unavailable.")
        for item, _ in pending:
            failures.record(item, "Capture dependency unavailable; install requirements-changelog-capture.txt.")
        return validate_manifest(result), failures
    needs_webgl = any(scene.get("fixture") in {"christmas_canopy", "seasonal_login"}
                      for _, recipe in pending for scene in recipe["scenes"])
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(
                args=list(SWIFTSHADER_ARGS) if needs_webgl else [],
            )
            try:
                for item, recipe in pending:
                    try:
                        _capture_change(browser, repo, item, recipe, assets, vendor_dir)
                    except (CaptureError, OSError, subprocess.SubprocessError, BrowserError, ValueError) as error:
                        LOGGER.exception("Historical capture failed for %s.", item["sha"])
                        failures.record(item, str(error) if isinstance(error, CaptureError) else "Historical capture failed; see capture logs.")
                    else:
                        if save is not None:
                            save(result)
            finally:
                browser.close()
    except (OSError, BrowserError):
        LOGGER.exception("Capture browser is unavailable.")
        for item, recipe in pending:
            if item["sha"] not in failures.shas and not _cached(item, assets, recipe):
                failures.record(item, "Capture browser unavailable; install the Playwright Chromium browser.")
    return validate_manifest(result), failures


def prepare_assets(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    for url, name in VENDOR_ASSETS.items():
        with urllib.request.urlopen(url, timeout=30) as response:
            data = response.read(2 * 1024 * 1024 + 1)
        if len(data) > 2 * 1024 * 1024:
            raise CaptureError("Capture vendor asset exceeds its size limit.")
        if hashlib.sha256(data).hexdigest() != VENDOR_HASHES[name]:
            raise CaptureError("Capture vendor asset failed its pinned integrity check.")
        destination = (directory / name).resolve()
        if not destination.is_relative_to(directory.resolve()):
            raise CaptureError("Capture vendor asset escaped its directory.")
        destination.write_bytes(data)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog="Capture exits 3 only when all remaining failures are missing UI recipes; retry other capture failures.",
    )
    parser.add_argument("--manifest", default=str(MANIFEST_PATH))
    parser.add_argument("--repo", default=str(ROOT))
    parser.add_argument("--recipes", default=str(RECIPES_PATH))
    parser.add_argument("--vendor-dir", default=str(ROOT / ".changelog-capture-vendor"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare-assets", action="store_true")
    mode.add_argument("--failure", help="Record a capture setup failure without launching the browser.")
    mode.add_argument(
        "--check-coverage", metavar="BASE_SHA",
        help="Warn about missing UI recipes in BASE_SHA..HEAD without capturing or writing a manifest.",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    if args.check_coverage is not None:
        try:
            check_coverage(args.repo, args.recipes, args.check_coverage)
        except (OSError, ValueError, TypeError, subprocess.SubprocessError) as error:
            LOGGER.warning("UI recipe coverage check failed: %r", error)
            print("::warning::Could not check UI recipe coverage. Verify the base SHA, Git history and recipe configuration.")
        return 0
    try:
        if args.prepare_assets:
            prepare_assets(args.vendor_dir)
            return 0
        path = Path(args.manifest)
        manifest = json.loads(path.read_text(encoding="utf-8"))
        result, failures = capture_manifest(
            manifest, Path(args.repo), Path(args.recipes), vendor_dir=Path(args.vendor_dir),
            failure=args.failure, save=lambda snapshot: _write_manifest(path, snapshot),
        )
        _write_manifest(path, result)
        print(f"Captured {len(result['commits']) - len(failures)} of {len(result['commits'])} change(s); {len(failures)} need evidence.")
        if not failures:
            return 0
        return 1 if failures.retryable else 3
    except (CaptureError, OSError, ValueError, urllib.error.URLError):
        LOGGER.exception("Changelog capture could not complete; the generated manifest remains unpublished without evidence.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
