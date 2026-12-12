# Construction BOQ Changes — Phase 4

Odoo 20 Community original construction BOQs, review, approval and immutable
baseline evidence. Amounts are tax-exclusive. Sales order links are reference-only.

Phase 2 adds incremental site measurements, independent verification and approval,
partial quantity corrections, immutable measurement snapshots, supporting evidence,
native entry wizards, assigned review activities and live per-item excess controls.
Measurement approval records physical facts. It confers no commercial authorization,
certification, revenue recognition or invoice eligibility. External reference
uniqueness reduces duplicate references. It cannot
establish that physical work was reported only once.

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

See `.test/phase2_report.md` and `.test/phase2_requirements_mapping.md` for actual
executed checks, installation/upgrade evidence, performance observations and limits.
UI verification uses real ORM view/field/action/menu contracts. Visual browser,
CSS and responsive rendering are not verified, per the user's backend-only preference.

## Commercial changes

The addon explicitly depends on Community `project`, `sale`, `mail`, `uom`,
`portal` and `account`. Phase 4 adds explicit progress certification, draft customer billing and quantity-linked credits.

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

Automated Odoo tests live in `tests/`; local scripts, reports, runtime data and logs
live in `.test/` and must be excluded from release packages in Phase 6. Use isolated
databases only. The concurrency suite intentionally commits its own dedicated
fixtures to exercise independent PostgreSQL transactions. Do not run it on a
customer database. See `.test/phase1_report.md` for executed evidence and status.

Optional linked sales orders require the user's normal Sales access. BOQ roles do not grant Sales permissions.

Every original section/item mutation also increments a protected parent counter. This forces a PostgreSQL serialization failure for stale transactions even when the monetary total remains zero.

## Phase 5 control center

Open **Construction BOQ → Dashboard → BOQ Control Center**. Select a contract currency before comparing monetary totals. The search box accepts a contract reference or title and narrows the first 80 contract choices. Use the expanded details for individual contracts. The dashboard renders up to 12 contracts per page. Clear filters after changing permitted companies.

Current balances use approved baselines and revisions, active allocations priced at the original tranche rates, approved certification less reversals, and linked untaxed billing only. Deductions carry a minus sign. Proposed changes include outstanding stale proposals. A credit stays held until release or an eligible approved reversal consumes it. The dashboard withholds available totals when reconciliation fails. Open the affected contract, run the existing reconciliation and review its allocation and exception records. The dashboard never changes accounting records.

Period activity uses inclusive UTC approval dates for measurements, client-authorized revisions and certificates. Linked posted invoices and credits use their accounting date. Monthly amounts are in contract currency. Multiple currencies switch monthly activity to document counts. Neither activity nor the current balances reconstructs a historical closing balance. Billing and certification percentages measure financial progress. Payments, retention, advances and retrospective escalation are excluded.

Use **Print** from the relevant contract, revision, measurement, variation or certificate. For a difference report open an approved revision, compare with an earlier revision on the same contract, then print. Use native list export for permitted source records and group monetary data by currency. A portal grant is required for every version-specific download.

### Reminder settings

A BOQ administrator creates a rule per company and category under Configuration. Workflow activities continue without a schedule. Scheduled processing is daily, as the Odoo system user. It locks each enabled rule and reviews up to 100 matching source records per invocation, advancing a cursor. Additional batches resume on subsequent runs. Allow for this delay on larger databases. The last batch result is shown in the rule list. Calendar days use UTC. A zero-day threshold makes the record due immediately. Positive repeat intervals also determine when an eligible escalation user takes priority.

Verification and internal review start at submission. Measurement approval starts at verification. Client follow-up starts when the current version is offered to the client. Unbilled work uses certificate approval or later cancellation/release events. Draft billing starts at reservation, credit disposition at posting, and exceptions at detection. Assign users to the company, project and contract with the required role. Billing reviewers also need invoice permissions. Review missing recipients and errors before retrying. Automatic customer reminders are disabled by default. Only opt in for client follow-up after checking the customer's explicit portal grants and addresses. Mail queue state does not establish delivery or approval.
