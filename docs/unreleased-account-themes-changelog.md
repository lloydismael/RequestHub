# Unreleased: Account themes

**Settings → Themes** replaces [13 preview cards](../hub/changelog_assets/pending-account-themes/picker-before.png) with [seven labeled swatches](../hub/changelog_assets/pending-account-themes/picker-after.png): Default, Blue, Teal, Violet, Amber, Black OLED and Christmas. The swatches wrap on small screens. Select one with a pointer or the arrow keys to preview it. A checkmark shows the selection and an outline shows keyboard focus. **Apply Theme** saves changes across devices. **Cancel preview** restores the saved theme.

Light and dark mode remain independent. Black OLED uses true black for dark pages and main panels, charcoal for raised controls and report tiles, and neutral colors in light mode. Blue, Teal, Violet and Amber coordinate dark navigation, forms, dashboards, tables, charts, reports and trackers. Dashboard warning and overdue highlights remain visible on hover. Default keeps its original appearance.

## Compatibility and maintenance

- Christmas remains selectable year-round with its effects, Light flow controls and `#christmas` preview link. The seasonal default is unchanged. Tests cover keyboard access to Christmas, cancellation and saving outside the season.
- Existing accounts keep retired themes until they apply a replacement. Custom colors remain editable for accounts using Custom. The form still accepts legacy identifiers. The accounts migration `0040_account_theme_presets` changes model choices without rewriting account data.
- Removed obsolete theme-card styles, refreshed stylesheet cache keys and updated the [user guide](using-request-hub.md). Django and Chromium regression tests cover selections, saving, keyboard preview, responsive layout, appearance switching, cancellation, legacy preferences and dashboard alerts.

## Verification

Captured both dark-mode screenshots with a synthetic account. Checked the picker at 320, 375, 812 and 1440 px. Sampled preview status, Apply Theme and selected-label contrast exceeded 8.5:1 for Blue, Teal, Violet, Amber and Black OLED.

In **Notifications → Changelogs**, a reader could not see the draft or retrieve either PNG (HTTP 404). After test publication in disposable SQLite, both images appeared and matched the originals byte-for-byte. No live release was published.
