# activity-location · V1 — offline Philippines map in Sign-In Logs

Approved technical specification. Inherits [scope, conventions and isolation rules](capability-map.md). Consumes the independent [network](SPEC-signin-network.md) and [device](SPEC-device-location.md) records.

## Display and access

Extend Management → Sign-In Logs → **IP & location**, not the engineer activity report. Keep the current IP summary, provenance, optional browser egress, approximate network city and search. Label the network as an estimate of the connection. Add a separate **Device location at sign-in** section to the expandable detail with the device status or a captured reading. Never use network data to fill a missing device field.

The initial rollout leaves both geographic paths empty. In this mode, skip offline lookup and display only coordinates, accuracy radius and localized capture time for a shared reading. Do not show missing-pack warnings or placeholders for deliberately disabled features. The independent network summary remains unchanged.

Illustrative synthetic detail with optional geographic packs enabled, not a verified address:

```text
Network             Localhost · public IP not observed
Device at sign-in   Sample City, Sample Province, Philippines
Accuracy            45 m radius · device estimate
Captured            20 Dec 2026, 1:48 PM PHT
                    [Local map with pin and radius]
```

Show coordinates as accessible text alongside the map, with units and localized capture time including zone. Keep keyboard expansion, focus, touch targets, light/dark themes, live timers and pagination. An estimated point and its uncertainty must be distinguishable without color alone. Do not add coordinate search, public links, directions, exports or automatic external requests.

- Reuse the exact Sign-In Logs authorization in [admin_tools.py](../hub/views/admin_tools.py) and [mixins.py](../hub/mixins.py) for HTML, fragments and map responses. No broader staff access or new superuser-only restriction. Never expose readings through unrelated tabs, public files or Django admin by default.
- Load the one-to-one status with the paginated activity query. No per-row database reads, maps or geographic lookups on page load. Enhance [management.html](../templates/hub/management.html) on expansion using local script and styles. Load only the selected record's detail/map using a log identifier, not coordinates in the URL. Recheck permissions and record existence on every request. Return private, no-store responses. A read must not create data or renew the target's session.

## Offline approach

The existing IP city database cannot reverse-geocode coordinates. No map dataset ships with the app. Use two licensed, versioned, read-only files provisioned outside static/media, source control and container images on F5 and every Azure instance. Set `SIGN_IN_PLACE_DB` and `SIGN_IN_MAP_MBTILES` to absolute paths. See [pack preparation and validation](../docs/local-development.md#prepare-the-philippines-map-files). Do not distribute third-party data with the feature.

1. **Place:** local SQLite index of Philippine city/municipality boundaries with bounding boxes, polygon or multipolygon geometry in WGS84 longitude/latitude, locality, optional province or region, and country. Use bounding-box filtering followed by point-in-polygon with holes. Return an approximate locality for the pin centre, not a street address. Where province does not apply, use the region. Avoid guessing the nearest city for offshore, ambiguous or uncovered points.
2. **Map:** local raster MBTiles (Web Mercator, TMS rows, 256-pixel PNG tiles). Compose a bounded static image server-side with existing Pillow. Centre the pin, scale a labelled accuracy circle in metres at that latitude, and choose an available zoom that shows the radius when possible. Indicate clipping or an out-of-scale circle explicitly. Reject unsupported geometry, invalid tiles or out-of-bounds requests gracefully. No remote tiles, SDKs or geocoding APIs.
3. **Provisioning:** document the input schema, preparation and validation of the local pack, geographic bounds, supported zooms, licence, attribution, version, integrity checks, replacement and rollback. Include required attribution in the detail. Place labels and basemap reflect the installed dataset version, not a historical address. Actual licensed data and organizational clearance are prerequisites for a Philippines rollout, not prerequisites for synthetic tests.
4. **Independent fallback:** if a place or map is missing, corrupt or outside coverage, show the specific missing component and retain the other available details. Coordinates, accuracy and time remain visible for authorized viewers of valid readings. Never present blank imagery as a working map or contact a third party. If no reading was obtained, show the [device outcome](SPEC-device-location.md#status-contract-and-success-criteria) without a map request.

## Acceptance and verification

Use original synthetic polygons and raster fixtures with known centres, tile seams, islands, holes, disputed edges and known pixel distances. Assert correct place and pin, latitude-adjusted radius at multiple zooms, missing file behavior, partial data and outside-Philippines fallback. Deny anonymous and unauthorized viewers, including direct requests for imagery; verify revoked access, no-store and deletion. Verify query budgets and no geography work on unrelated tabs. In Chromium at phone and desktop widths check keyboard behavior, readable non-map equivalents, no overflow, no third-party map traffic, network-only historical rows, combined results and all decline/failure states.

The browser tests cover both the user prompt and Management. Run in the [isolated environment](capability-map.md#validation-environment):

```powershell
$env:RUN_DEVICE_LOCATION_BROWSER_TESTS='1'
rtk .\.venv\Scripts\python.exe manage.py test hub.test_activity_location hub.test_offline_location accounts.test_device_location_browser hub.test_management_performance accounts.test_sign_in_logs --settings=request_hub.settings_ci --noinput
rtk .\.venv\Scripts\python.exe manage.py test hub.test_changelogs.ChangelogTests.test_public_feed_excludes_drafts_and_future_releases hub.test_changelogs.ChangelogTests.test_screenshots_follow_visibility_and_disable_caching --settings=request_hub.settings_ci --noinput
```

Release evidence must compare the previous and changed sign-in experiences using synthetic records only, include map and failure states, and verify unpublished evidence stays hidden and published comparisons are visible in Notifications → Changelogs. No changes to production records for verification.
