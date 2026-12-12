# Construction BOQ Changes

Golok Technology · Odoo 20 Community only · OPL-1

Keep the original bill of quantities (BOQ), site records, approved changes and customer billing together. A measurement records work on site. A client-approved change can authorize excess work. Certification requires separate approval, and a billing officer chooses what to invoice. Posting records the invoice. Payment and reconciliation are separate accounting steps. A posted credit stays on hold until a documented decision.

## Installation and first contract

1. Put the intact gt_construction_boq_changes directory on the server's addons path. Restart Odoo, update the Apps list in developer mode and install Construction BOQ Changes. Standard dependencies are Project, Sales (sale), Units of Measure, Discuss (mail), Portal and Accounting (account). Use a working PDF renderer and configure outgoing mail, the public portal URL and scheduled jobs. Check portal links with a test customer before inviting clients.
2. Select the issuing company. Set its currency, localization and chart of accounts. Configure receivables, a sales journal, income accounts, payment terms, exchange rates and fiscal positions. Use saleable service products with compatible units and tax-exclusive sales taxes. Check product price precision before entering fractional rates.
3. Give staff the appropriate BOQ roles in user settings. Grant access to the company and project, then assign the people to the contract. Keep preparer and approver duties separate. Grant standard invoicing permissions independently. Create the customer, its portal contact and the project.
4. As a Quantity Surveyor create a contract under Construction BOQ. Choose the customer, project, currency, dates and manager. Save, add sections with distinct codes and assign each item to its section. Enter the item code, service, description, unit, quantity and rate. Check the untaxed total before submitting.
5. The manager checks the scope, enters notes and the approval reference and approves the baseline. Return errors to draft before approval. After activation, use variations to change the approved schedule.
6. Open measurements for the active contract. Set the period, measurement date and location. Add BOQ items and enter only the increment for this sheet. Attach evidence or enter its external reference. Check previous, current, cumulative and excess quantities, then submit. A surveyor verifies the evidence and a manager records the approval decision. Review excess before certification.
7. To correct a mistake, start a correction from the approved source, identify its line, give the reason and quantity and submit for review. If protected, settle commitments first as described below.

## Site work and responsibilities
Site Engineers and Surveyors prepare and edit their own assigned drafts. Surveyors
verify submitted evidence; Contract Managers approve verified sheets prepared by
someone else. Multiple roles never permit preparer self-approval. Billing Officers
have read-only access to assigned approved measurements; viewers read permitted
history. Administrators retain all workflow and historical immutability controls.

Only approved standard quantities less approved source-linked corrections enter
official actuals. Submitted and verified quantities appear separately as signed
pending quantities. The quantity service resolves effective authorization from
commercial work identities and their rate events. Per item,
cumulative = previous + current (or previous - correction), remaining = max(authorized
- cumulative, 0), excess = max(cumulative - authorized, 0). Incremental excess is
the excess increase; corrections expose excess reduction. Physical progress may
exceed 100%; undefined progress is identified separately. Incompatible units are
never added into a contract quantity or physical progress total.

All measurement mutations share the existing contract lock. Site Engineers do not
receive contract write permissions: after real role, record and project checks,
only the protected contract mutation counter is elevated for PostgreSQL snapshot
serialization. Sequence setup and immutable audit insertion use the existing narrow
elevations. Approval rechecks the quantity/rate/UoM verification fingerprint and
requires renewed verification when stale. Normal business operations never commit.

Approved sheets, lines, source links, audit records and evidence are immutable through
ORM, imports and RPC. Supporting files remain private under parent access checks,
including binary and ownership token paths. Correction wizard uploads belong to the
owning transient wizard until securely transferred to its new draft measurement.
Photos/files or an external evidence identifier are required before submission.
Review notes and an approval reference are required for final approval; excess also
requires the manager's explicit commercial-authorization acknowledgement.

The Add BOQ Items wizard deliberately starts quantities at zero and requires actual
entry before adding lines. Each BOQ item appears at most once per sheet; use separate
sheets and locations for distinct work areas. Corrections refer only to approved
standard source lines, never to another correction. Restoring work requires a new
standard measurement with descriptive reference to the preceding correction.

## Commercial changes

The addon explicitly depends on Community `project`, `sale`, `mail`, `uom`,
`portal` and `account`. The addon includes explicit progress certification, draft customer billing and quantity-linked credits.

1. Approve the original contract. Its immutable snapshot establishes Revision 0.
   On upgrade, the migration maps original items to work items, links all sheets
   and replays approved sheets by approval sequence. Check Commercial Exceptions
   if a contract has missing or inconsistent history. A discrepancy rolls back
   that contract's reconstruction and blocks new commercial approval.
2. A Contract Manager opens Authorized Client Approvers and grants permission to
   a specific active portal account for this customer and company. Revoke and
   grant actions preserve the user, contact and acting manager in the audit log.
3. A Quantity Surveyor creates a variation or starts from a live excess item.
   Each existing item accepts one instruction per proposal. For reductions
   or prospective repricing, select the unused quantities by tranche. Omission
   requires zero actual work and no submitted or verified measurements.
   An increase on the same identity restores omitted scope. For new work supply
   a service, compatible unit, description and normalized commercial section
   code and name. Reusing a section code requires the existing section name.
4. Save before uploading files. Use the client evidence field to share reviewed
   documents. Chatter and internal evidence are private. Submission freezes the
   proposal and its file checksums. Returning to draft requires a reason.
   Previously reviewed files remain immutable. Remove their links from the
   draft and upload new evidence for a replacement version.
5. A different Contract Manager reviews the evidence and impact, records notes,
   approves internally and queues a portal invitation. Outgoing means queued,
   exception means failed and sent reflects the server handoff. No receipt or
   legally certified signature is implied. Manual resend is available.
6. The client signs in at `/my/construction-variations`. The client can approve
   the complete version or reject it with a reason. Use Create New Draft on a
   rejected proposal to prepare a replacement with fresh evidence. Each accepted
   version creates one locked revision. A conflicting revision or affected
   measurement requires a new review.

Portal users have no BOQ ORM grants. The private portal resolver checks the
authenticated account against explicit contract grants before selecting orders
with elevated access. QWeb receives a limited set of fields. Downloads require
the authorized proposal, matching version, file membership and checksum.
Decision POSTs require CSRF and the recorded version and digest. The service
retains the real actor, locks and touches the contract, rechecks authorization,
recalculates the proposal and applies it within one database savepoint.

Rate tranche IDs establish oldest-first priority. Events carry signed changes
to authorization, allocated quantity and excess. Reallocation transfers excess
to capacity in source approval order. Corrections reverse source excess first,
then exact allocations in reverse event order. Released capacity retains its
original rate and can cover other excess. The current schedule and net allocations
are derived from events. Revision lines retain the authorization schedule at
approval independently of later measurements. Amounts are rounded once per item
after summing its components. Pending positive and negative exposure can overlap.

Roles are additive. Viewer, Site Engineer and Billing Officer can read assigned
contracts only. Quantity Surveyors create and edit draft BOQs and submit them.
Contract Managers review, return, approve and manage draft responsibility. Managers
have no draft item create/edit privileges unless also assigned Surveyor.
BOQ Administrators imply both roles and can see all BOQs in their permitted active
companies. They cannot edit submitted or activated original BOQs or audit records.
Contract creation can nominate company-authorized internal staff; subsequent
responsibility changes require Contract Manager. Ordinary internal users receive
no BOQ access. Assign Project access separately as appropriate.

Contract references use lazily generated per-company standard Odoo sequences.
Sequence operations and append-only audit creation elevate access only after
verifying the caller and target. Attachment ownership checks inspect only resource
metadata with elevation after validating the standard ownership credential, then
require real user access to the BOQ parent. Standard scoped binary tokens also
require parent access and never grant public BOQ access. No context flag grants authorization.
All business mutations lock the parent with Odoo's verified `lock_for_update()`;
contention raises LockError for transaction retry. No application code commits.
Audit/snapshot fields cannot be written even with administrative elevation.
Contracts with audit history are preserved rather than deleted.

Use native Odoo UoMs. Compatibility follows the Odoo 20 reference-unit hierarchy;
quantity precision uses the Product Unit decimal precision (there is no legacy
UoM category or per-UoM rounding field). No standard UoMs are duplicated.

Snapshots use canonical JSON, SHA-256 and permanent original item database IDs.
Snapshots retain copied master-data labels, factors, precision and monetary values.
A database administrator remains able to modify SQL directly; no external signing
or tamper-proof storage is claimed. Attachments retain Odoo parent-record access
checks; BOQ attachments cannot be public or token-accessible and are frozen on
submission. Additional submitted evidence requires an authorized return to draft.

## Certification and billing

Use Financial reconciliation on an active contract. A surveyor loads eligible
measurements and enters quantities explicitly. Earlier measurements are marked
as carried forward. Submission freezes the evidence and calculated rates. A
different manager reviews the snapshot. Return a stale review and resubmit to
refresh capacity. Cancel and replace the draft to change its source lines.
Approval alone creates no accounting entries.

The billing officer also needs standard Odoo invoicing access. Load approved
segments from one contract, select a sales journal, enter quantities and preview
the standard tax totals. The preview rolls back the draft and reservations.
Confirm to create a draft and use Accounting to post it. Cancel a draft and
regenerate to change commercial details. The standard receivable, payment
status, taxes and company currency conversion belong to Accounting. BOQ
reconciliation uses untaxed contract currency. A separately linked BOQ Billing
Rounding line can represent one currency increment. Combine residual quantities
or check tax, product price precision and currency settings if exact billing fails.

Create BOQ Credit Note uses a posted invoice and positive source quantities.
Posting places each credit on hold. A manager documents a release, certification
review or dispute. Complete reversals consume the most recent eligible segment
of an item first. A second manager must approve. Released physical work stays
blocked until reviewed or resolved by an approved matching correction.

For a linked sale, a manager must confirm the whole order is dedicated to
this contract. Use a separate order for unrelated work. The dedicated order
is reference-only and its standard invoiced quantities are never fabricated.
Manual invoices or separate orders without these links cannot reliably be
detected. Accounting users retain standard visibility of accounting records,
including invoice descriptions. Construction evidence and approval history
require BOQ access, an allowed company and the parent project's visibility.
No group in this addon grants accounting access. Check reconciliation from
the contract to refresh exceptions. Investigate discrepancies at their source.
Never edit posted amounts to clear a warning.

Optional linked sales orders require the user's normal Sales access. BOQ roles do not grant Sales permissions.

Every original section/item mutation also increments a protected parent counter. This forces a PostgreSQL serialization failure for stale transactions even when the monetary total remains zero.

## Control center

Open **Construction BOQ → Dashboard → BOQ Control Center**. Select a contract currency before comparing monetary totals. The search box accepts a contract reference or title and narrows the first 80 contract choices. Use the expanded details for individual contracts. The dashboard renders up to 12 contracts per page. Clear filters after changing permitted companies.

Current balances use approved baselines and revisions, active allocations priced at the original tranche rates, approved certification less reversals, and linked untaxed billing only. Deductions carry a minus sign. Proposed changes include outstanding stale proposals. A credit stays held until release or an eligible approved reversal consumes it. The dashboard withholds available totals when reconciliation fails. Open the affected contract, run the existing reconciliation and review its allocation and exception records. The dashboard never changes accounting records.

Period activity uses inclusive UTC approval dates for measurements, client-authorized revisions and certificates. Linked posted invoices and credits use their accounting date. Monthly amounts are in contract currency. Multiple currencies switch monthly activity to document counts. Neither activity nor the current balances reconstructs a historical closing balance. Billing and certification percentages measure financial progress. Payments, retention, advances and retrospective escalation are excluded.

Use **Print** from the relevant contract, revision, measurement, variation or certificate. For a difference report open an approved revision, compare with an earlier revision on the same contract, then print. Use native list export for permitted source records and group monetary data by currency. A portal grant is required for every version-specific download.

### Reminder settings

A BOQ administrator creates a rule per company and category under Configuration. Workflow activities continue without a schedule. Scheduled processing is daily, as the Odoo system user. It locks each enabled rule and reviews up to 100 matching source records per invocation, advancing a cursor. Additional batches resume on subsequent runs. Allow for this delay on larger databases. The last batch result is shown in the rule list. Calendar days use UTC. A zero-day threshold makes the record due immediately. Positive repeat intervals also determine when an eligible escalation user takes priority.

Verification and internal review start at submission. Measurement approval starts at verification. Client follow-up starts when the current version is offered to the client. Unbilled work uses certificate approval or later cancellation/release events. Draft billing starts at reservation, credit disposition at posting, and exceptions at detection. Assign users to the company, project and contract with the required role. Billing reviewers also need invoice permissions. Review missing recipients and errors before retrying. Automatic customer reminders are disabled by default. Only opt in for client follow-up after checking the customer's explicit portal grants and addresses. Mail queue state does not establish delivery or approval.

## Troubleshooting and recovery

- **Missing record or action** — Check active companies, project visibility, assignment, role and state. For clients, check the exact account, active grant, version and proposal status. Reissue a stale proposal through review.
- **Blocked correction** — Cancel eligible draft reservations first. Use quantity-linked credits for posted work and choose certification review where appropriate. Reverse a whole eligible certificate line, newest first for the item. Partial line reversals are unavailable. Obtain independent approval and resolve the resulting recertification hold by matching correction or authorized release. Never delete the source evidence.
- **Billing mismatch** — Check the selected quantities against allocations, holds and active reservations. Compare untaxed totals in one contract currency. Check product income accounts, tax mapping, currency precision and accounting locks. Contact the accountant before changing configuration.
- **Upgrade** — Back up the database and matching filestore. Upgrade the module on a restored copy first. Check original totals, revisions, evidence files, billing balances, grants and scheduled jobs before production deployment.
- **Uninstall** — Treat removal as destructive. It can drop BOQ tables, links and approval evidence even when standard accounting documents survive. Retire access instead on a populated system. Never remove posted documents to force an uninstall. Recovery requires a consistent database and filestore restore.

## Scope

This addon focuses on customer BOQs. It excludes full construction ERP, tendering, BIM/CAD, measuring devices, subcontractor vendor billing and general construction cost accounting. There is no retrospective price escalation, arbitrary historical repricing, partial approval of a proposal, legally certified digital signature, retention calculation, advance recovery, down-payment allocation, price-only credit, custom tax engine, automatic posting, automatic refunds or automatic payment registration. Local statutory compliance needs independent review. Enterprise features and third-party integrations are outside the supported scope.

For a demonstration or technical assistance contact [Golok Technology](mailto:patelyash.gokul@gmail.com) at patelyash.gokul@gmail.com. Include the module version and sanitized steps to reproduce an issue. Keep credentials and private customer records out of support requests.
