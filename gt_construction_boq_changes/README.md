# Construction BOQ Changes — Phase 2

Odoo 20 Community original construction BOQs, review, approval and immutable
baseline evidence. Amounts are tax-exclusive. Sales order links are reference-only.

Phase 2 adds incremental site measurements, independent verification and approval,
partial quantity corrections, immutable measurement snapshots, supporting evidence,
native entry wizards, assigned review activities and live per-item excess controls.
Measurement approval records physical facts. It confers no commercial authorization,
certification, revenue recognition or invoice eligibility. No invoices or variations
are created. External reference uniqueness reduces duplicate references; it cannot
establish that physical work was reported only once.

Site Engineers and Surveyors prepare and edit their own assigned drafts. Surveyors
verify submitted evidence; Contract Managers approve verified sheets prepared by
someone else. Multiple roles never permit preparer self-approval. Billing Officers
have read-only access to assigned approved measurements; viewers read permitted
history. Administrators retain all workflow and historical immutability controls.

Only approved standard quantities less approved source-linked corrections enter
official actuals. Submitted and verified quantities appear separately as signed
pending quantities. Original authorization and reference rates resolve centrally
from Phase 1 approval snapshots; Phase 3 can extend this resolver. Per item,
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

The addon depends on Community `project`, `sale`, `mail`, and `uom`. `sale` brings
Accounting and Portal transitively; this addon grants neither portal/public
access nor billing capabilities. Their presence is necessary for the optional
sales order reference. LGPL Community dependencies are compatible with OPL-1.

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

Later phases must reference stable original item IDs. Phase 4 must address
parallel billing against any linked sales order before enabling billing. Future
measurements must retain actual excess quantities; certification must block excess
until variation approval, and future rates must affect eligible unmeasured scope
prospectively. Future billing must use standard account.move/account.move.line.
No future-phase placeholder models are registered.

Automated Odoo tests live in `tests/`; local scripts, reports, runtime data and logs
live in `.test/` and must be excluded from release packages in Phase 6. Use isolated
databases only. The concurrency suite intentionally commits its own dedicated
fixtures to exercise independent PostgreSQL transactions. Do not run it on a
customer database. See `.test/phase1_report.md` for executed evidence and status.

Optional linked sales orders require the user's normal Sales access. BOQ roles do not grant Sales permissions.

Every original section/item mutation also increments a protected parent counter. This forces a PostgreSQL serialization failure for stale transactions even when the monetary total remains zero.
