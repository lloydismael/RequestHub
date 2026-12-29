# REQ Reference Service Name sourced from SQR Service description

Date: 2026-12-28  
Status: Accepted — Option A implemented  
Size: Medium  
Preview: [req-reference-service-name-preview.html](../../preview/req-reference-service-name-preview.html)

## Intent

Make the REQ **Reference Service Name** come from the linked SQR’s **Service description** (`SqrSubmission.project_title`), so the REQ and SQR visibly point at the same service and the link is obvious in both directions.

The SQR page already shows the linked REQ. This change adds the missing REQ-side link: the service name should identify its SQR source and stay trustworthy when the SQR changes.

## Goals

- Show the SQR Service description as the REQ Reference Service Name.
- Make the SQR source visible and clickable from the REQ.
- Keep the existing SQR-to-REQ link intact.
- Preserve legacy custom names, multiple existing links, read-only users, and users without SQR visibility.
- Keep the overview compact, responsive, dark-mode compatible, and keyboard accessible.

## Non-goals

- Changing SQR customer ownership or request assignments.
- Changing the SQR Service description field itself.
- Backfilling or inferring links from existing free-text names.
- Redesigning the SQR page beyond the reciprocal link already present.

## Current behavior

- `Request.reference_service_name` stores text.
- `RequestServiceSource` stores request–SQR pairs.
- Selecting an SQR copies its `project_title` into the REQ name at selection time.
- Renaming the SQR later does not update the saved REQ name.
- The REQ overview shows the saved name and linked SQR reference codes.
- The edit form is a searchable combobox; typing alone does not select an SQR.
- Changing the account clears the old reference; the account change must be saved before selecting a new SQR.
- Different-customer links require explicit confirmation.
- Clearing and saving unlinks; custom names and multiple links remain until replaced or cleared.

## Approaches

### Option A — Live projection from the primary linked SQR (recommended)

The REQ displays the linked SQR’s current `project_title` as the Reference Service Name. The SQR reference code is a clickable source chip. Renaming the SQR updates the REQ automatically.

- **Chosen direction if approved:** strongest link, least drift, clearest source of truth.
- **Rule needed:** one primary SQR per REQ. Additional existing links remain visible as secondary references.
- **Fallback:** legacy custom names and unlinked records keep their saved text. If the primary SQR is deleted, show the saved name. If it is inaccessible, show the saved name with **Source SQR unavailable** to users with SQR access. If its title is empty, show **Not set** with **SQR Service description is empty**.
- **Edit behavior:** while linked, the name is read-only; users change the linked SQR or unlink. Custom text is only for legacy or unlinked records.
- **Trade-off:** requires a primary-SQR rule and careful fallback handling.

### Option B — Saved snapshot with explicit refresh

The REQ keeps the name saved at selection time and shows the SQR source. If the SQR changes, the REQ shows a “SQR changed” prompt and a **Refresh from SQR** action.

- **Strength:** predictable, audit-friendly, no surprise text changes.
- **Weakness:** the REQ can drift from the SQR until someone refreshes it.
- **Rule needed:** compare the saved name with the current SQR title to detect drift.
- **Trade-off:** more state and a manual step; weaker guarantee that the two pages agree.

### Option C — Multi-SQR rollup

The REQ can link several SQRs. The primary SQR supplies the Reference Service Name; additional linked SQRs appear as secondary chips and lines.

- **Strength:** handles many SQRs per REQ without hiding any link.
- **Weakness:** needs a primary flag, rollup rules, and more UI.
- **Rule needed:** exactly one primary when any SQR is linked; secondary links are read-only in the overview.
- **Trade-off:** most flexible, most complexity.

## Recommendation

Choose **Option A — Live projection from the primary linked SQR**.

It directly satisfies the purpose: the REQ Reference Service Name is the SQR Service description, and the SQR code beside it makes the link visible. It removes the current drift where a renamed SQR leaves a stale name on the REQ.

## Design details for Option A

### Overview

- Label remains **Reference Service Name**.
- Value is the primary SQR’s current Service description.
- Beside the value: clickable SQR reference chip, e.g. `SQR-2026-0053 ↗`, linking to the SQR page.
- Status chip: **Live from SQR**.
- Actions: **Change linked SQR** and **Unlink**.
- Helper text: source of truth is the linked SQR; renaming the SQR updates this value automatically.
- If the SQR title is empty: show **Not set** with the SQR chip and **SQR Service description is empty**.
- If the SQR is unavailable: show the saved name with **Source SQR unavailable** to users with SQR access. If deleted, show the saved name without a source warning.
- If no SQR is linked: show the saved custom name if present; otherwise the existing empty state (`No SQRs listed for this account.` or `No SQR linked`).

### Edit mode

- While linked, the Reference Service Name input is read-only and shows the SQR title.
- Primary action: **Change linked SQR**.
- Secondary action: **Unlink**.
- No free-text editing while linked.
- Legacy or unlinked records keep the existing searchable combobox and custom-name behavior.
- Selecting an SQR sets it as the primary source; the name is no longer copied as independent text.

### Multiple links and legacy data

- Existing multiple links remain; migration `0078` marks the first linked SQR as primary.
- Secondary links stay visible as reference chips or a compact “Also linked” line.
- Legacy custom names remain as saved fallback until the user links an SQR or clears the field.
- No automatic backfill from existing names.

### Permissions and edge cases

- Read-only users see the live name and source chip but no edit actions.
- Users without SQR visibility see the saved name only; no SQR chip or source details.
- Different-customer links keep the existing confirmation and warning.
- Changing the account clears the old reference; save the account change before selecting a new SQR.
- SQR deletion or loss of access falls back to the saved name with a clear warning.
- SQR rename updates the REQ display automatically.

### Accessibility and responsive behavior

- SQR chip is a real link with an accessible name that includes the SQR reference.
- Status and warnings use text, not color alone.
- Focus-visible uses the existing 3px focus outline.
- Overview wraps cleanly at mobile width; chips and actions wrap below the value.
- Dark mode uses existing REQ/SQR theme tokens.
- Reduced-motion preference disables transitions.

## Decisions

| Decision | Choice | Reason |
|---|---|---|
| Source of truth | Primary linked SQR `project_title` | Matches the user’s stated source and removes drift |
| Rename behavior | Live update | Keeps REQ and SQR aligned |
| Primary rule | One primary SQR per REQ | Gives the name a stable source |
| Legacy names | Keep as fallback | Avoids data loss and surprise rewrites |
| Free-text while linked | Read-only | Prevents divergence from the SQR |
| SQR visibility | Clickable source chip | Makes the link obvious and navigable |
| Backfill | None | Avoids inferring links from names |

## Risks

- **Primary ambiguity:** existing REQs with multiple links need a deterministic primary rule.
- **Deleted or inaccessible SQR:** the live value disappears; fallback must be clear and safe.
- **Empty SQR title:** the REQ must show a useful empty state rather than a blank name.
- **Permission mismatch:** users who can see the REQ but not the SQR must not see restricted SQR details.
- **Query cost:** rendering the live title must not add per-row queries; prefetch linked SQR titles.
- **Migration:** adding a primary flag or changing save semantics needs a migration and regression coverage.

## Accepted decisions

1. **Primary source:** add `RequestServiceSource.is_primary` with a conditional unique constraint per request. Migration `0078` marks the first existing source per request as primary.
2. **Deleted SQR:** keep the saved fallback name. The source row cascades away, so the REQ returns to the saved state.
3. **Empty SQR title:** show **Not set** with the SQR chip and **SQR Service description is empty**. Do not block linking.
4. **SQR chip:** open the SQR tracker in a new tab with `focus` and `q` parameters.
5. **Legacy custom names:** editable only when no primary source is linked. While linked, the name is read-only; use **Change linked SQR** or **Unlink**.
6. **Hidden primary source:** keep the saved fallback visible, show **Source SQR unavailable** to users with SQR access, and lock the reference until the user unlinks or selects a visible SQR.
7. **Recovery:** older backups missing `is_primary` restore with `False`; the resolver falls back to the first source row.

## Left to the builder

- Add primary-source handling and migration `0078`.
- Update REQ overview and edit templates.
- Update `request-service.js` for read-only linked state, source chip, and unlink.
- Update CSS for source chip, status, warning, responsive, and dark mode.
- Add tests for live rename, fallback, permissions, multiple links, account change, and query budget.
- Update `docs/using-request-hub.md` and the unreleased changelog with before/after evidence.