# Using Request Hub

Start at **Dashboard**. What you can see and change depends on your role and the work assigned to you. Open **Notifications** for assignments, mentions, and release notes.

## Notifications

**Activity** opens on unread notifications. Choose **All** or **Read** to include older activity, then narrow the list by category. A dot on the category icon marks unread items. Use the request link to follow an update, the checkmark to mark it read, or **Reset** to return to the unread list.

**Changelogs** lists published updates. Expand a visual change to compare before and after, then select a screenshot to see it full size.

## Seasonal sign-in

When the Christmas sign-in theme is active, the lights run at full speed and snow falls in both appearances. Dark appearance also adds colored reflections from the bulbs. Drag the cord along the top or bottom of the card. Snow pauses while the tab is hidden or a theme change is in progress. If your system requests reduced motion, the scene stays still. Below 480 px, snow remains but the cord and bulbs are hidden.

## Request workflow

1. **Submit.** Choose an account, engagement type, product category, priority, and requested start date. Request Hub assigns a reference code.
2. **Assign.** An Admin or PM-ESG assigns the primary engineer and, when needed, a backup. The SLA due date adds **5 working days** for Medium priority or **3** for High, skipping weekends.
3. **Deliver.** On **Manage Request**, check **Current stage** and **Next action**. A request can have **Ongoing** status while its stage is still **Assigned**. The primary owner selects **Acknowledge request**, then sends the email from the draft that opens. Managers can use **Follow up** to start an update or **Reassign** to open the assignment field. Review and select **Post update** or **Save changes** to apply it. Open **Edit details** for the full form or **Related Activity Logs** to review hours. Engineers and admins with edit access can select **Add Activity Logs** in the header without expanding the logs.
4. **Close and review.** The primary engineer or an authorized management role marks the request complete. A request may have multiple linked Service Quotation Requests (SQRs). Linking a request is optional when filing an SQR.

### Reference Service Name

The REQ **Reference Service Name** is the **Service description** of its primary linked SQR. The overview shows the live name, a clickable SQR chip, and **Live from SQR**. Renaming the SQR updates the REQ automatically. The chip opens the SQR tracker in a new tab.

Choose **Link to Existing SQR** or **Change linked SQR** in Request Details. The dialog shows SQRs assigned to the request first. Search by number, service name or customer across SQRs you can view. If more than 50 match, narrow the search. Select one SQR. For a different customer, check both names and choose **Use as reference only** or go back. **Save changes** saves the reference without changing customers or SQR assignments. Create new SQRs only on the SQR page.

While an SQR is linked, the name is read-only. Use **Change linked SQR** to replace it or **Unlink** to remove the link and clear the name. Additional existing links remain visible under **Also linked**. Legacy custom names remain editable only when no SQR is linked. If the SQR Service description is empty, the REQ shows **Not set** with the SQR chip and **SQR Service description is empty**. If the SQR is deleted or unavailable, the REQ keeps the saved fallback name; users with SQR access see **Source SQR unavailable**. Users without SQR visibility see only the saved name.

In **Manage Request ? Edit details**, search **Reference Service Name** by SQR number or project title when no SQR is linked. The list shows SQRs you can view for this account. Check the number when titles match, select one row (or use the arrow keys and Enter), then select **Save changes**. Typing alone does not select an SQR.

Changing accounts clears the old reference; save the account change before selecting a new SQR. These actions do not edit the SQR itself.

### Updates and mentions

Type `@` or select **Mention** in Updates. Eligible recipients are the requestor, current primary and backup engineers, and active Admin or PM-ESG users. Use the arrow keys to select a name, Enter to insert it, and Escape to dismiss the list. Repeating the same mention does not send duplicate alerts.

## Role permissions

| Role | Access |
| --- | --- |
| **Requestor** | Create and track own requests, update eligible details, and post updates. |
| **Requestor-ESS** | Create and track own requests. These requests are visible in the PM-ESS dashboard scope. |
| **PM-ESS** | Create requests. **All Requests** shows Requestor-ESS records plus the PM’s own, not all company requests. **My Requests** shows only their own. |
| **PM-ESG** | Review, assign, and manage requests across the organization; access reports and exports; review SQRs assigned to them. PPT opens with **My Assigned** by default. |
| **Engineer** | View primary, backup, and SQR-linked requests. Current assignees can post updates; only the primary engineer can change status. Eligible engineers can log activity and file SQRs. |
| **On Hold** | Keep access to existing assignments, the personal activity graph, and engineer-scoped SQR filing and tracking. Cannot receive new assignments or add activity logs. |
| **Admin** | Manage requests, assignments, users, forms, and changelogs; access reporting and SQR review. |

Record-specific assignment and review rules still apply. The application’s **Admin** role is separate from Django staff and superuser status.

## Dashboards and reports

- **Dashboard:** Open a request from its reference code. Engineers can switch between primary and backup assignments.
- **Search requests (Admin and PM-ESG):** Type two characters to see up to eight suggestions from matching requests. Use the arrow keys and Enter, or tap a suggestion, to search for that text across all pages. Press Escape to dismiss suggestions or Enter without highlighting one to search your own words.
- **Operational:** Review active, completed and unassigned requests and the on-time rate. **Overdue** means due before today. **Due in 7 days** includes today through seven days from now. **Other active** covers later deadlines and requests without a due date. Unassigned work can fall in any of these groups.
- **Activity Logs:** Review total hours, billable hours, entries and accounts. Utilisation is the billable share of total hours. A dash means no hours were logged. Page through the detailed logs and edit entries where your role permits.
- **Filters** shows the selected months even when collapsed. Switching views and choosing **Export CSV** keep that period.
- Switch between **Bars** and **Table** in a ranking card. **Load more** opens the full ranking beyond the first five, including all activity accounts. **View chart values** shows exact figures. In **Needs Attention**, **Load more** shows up to ten urgent requests.

See [chart conventions](unreleased-chart-consistency-changelog.md#chart-conventions), [Reports details](unreleased-reports-overview-changelog.md), and [responsive navigation](unreleased-responsive-navbar-changelog.md).

## Quotations and project performance

- **SQR Tracker** provides List and Table views of the same authorized records. Within a filter field, selected options are combined as alternatives; different fields must all match. For Engineers and On Hold users, **My Assigned** matches the saved Assigned SSE, not the record creator.
- From the tracker, choose **To Reports** to see quotation and revenue breakdowns. Choose **To SQR Tracker** to go back.
- Approved quotations can be downloaded as branded `.eml` files. If you choose to open an Outlook draft, paste the copied formatted message into the blank draft body.
- **Project Performance Tracking (PPT)** summarizes saved Schedule, Budget/Effort, and Quality assessments. Blank dimensions are **Not assessed**. Ratings are not inferred from dates or progress percentages.

See [tracker filters, delivery, and maintenance](unreleased-sqr-unified-tracker-changelog.md) and [PPT navigation and defaults](unreleased-ppt-navigation-changelog.md).

## Profile and administration

In **Settings → Themes**, select **Default**, **Blue**, **Teal**, **Violet**, **Amber**, **Black OLED**, or **Christmas** to preview it. Choose **Apply Theme** to save across devices or **Cancel preview** to return to your saved theme. The light/dark switch is separate: Black OLED uses true black in dark mode and neutral colors in light mode.

Select **Christmas** year-round to adjust effects and **Light flow**. Select **Apply Theme** to save your settings across devices. Light flow starts at **100%** for new accounts. The one-time speed reset does not change reduced-motion or other effects preferences.

Retired themes remain active until you apply a replacement. They are no longer available to reselect.

For authorized administrators, the [Form Editor guide](form-editor.md) covers form customization, and the [Admin Profile guide](unreleased-admin-profile-tools-changelog.md) covers Classic Tracker visibility and recovery options.
