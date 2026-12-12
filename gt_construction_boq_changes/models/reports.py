# Copyright 2026 Golok Technology. License OPL-1.
import json
from odoo import fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import format_amount, format_date, format_datetime, formatLang
from .boq import PREFIX, role
from .ledger import digest
from .variation import PENDING

PORTAL_PRINT = object()
FINANCIAL = ('running','unbilled','summary')


class Compare(models.TransientModel):
    _inherit = 'gt.boq.compare'

    def action_print_comparison(self):
        self.ensure_one()
        self.check_access('read')
        self._validate()
        return self.env.ref(PREFIX+'pdf_comparison').report_action(self)


class Reports(models.Model):
    _inherit = 'ir.actions.report'

    def _get_rendering_context(self, report, docids, data):
        if not report.report_name.startswith(PREFIX+'print_'):
            return super()._get_rendering_context(report,docids,data)
        kind = report.report_name.split('print_',1)[1]
        if not docids or any(type(i) is not int or i<=0 for i in docids):
            raise AccessError('Select authorized documents.')
        if kind=='customer':
            if self.env.context.get('boq_print') is not PORTAL_PRINT or len(docids)!=1:
                raise AccessError('Use the secure client portal.')
            docs = self.env[report.model]._portal_records(docids[0])
            if not docs or docs.proposal_version!=self.env.context.get('boq_version') or docs.state not in ('approved','awaiting_client'):
                raise AccessError('Unavailable proposal.')
            if docs.state=='awaiting_client':
                docs._fresh()
        else:
            groups = {'variation':('manager','surveyor'), 'measurement':('manager','engineer','surveyor'),
                      'certificate':('manager','surveyor','billing')}
            role(self.env, *groups.get(kind,('manager','billing') if kind in FINANCIAL else ('viewer',)))
            docs = self.env[report.model].browse(docids)
            docs.check_access('read')
            contracts = docs if report.model=='gt.boq.contract' else docs.contract_id
            contracts.check_access('read')
            contracts.project_id.check_access('read')
            if docs!=docs.exists() or contracts.company_id-self.env.companies:
                raise AccessError('Unavailable document.')
        return dict(doc_ids=docids,doc_model=report.model,report_type=data.get('report_type'),
                    pages=[self._statement(kind,report.name,d) for d in docs])

    def _statement(self, kind, title, d):
        c = d if d._name=='gt.boq.contract' else d.contract_id
        env,cur = self.env,c.currency_id
        notes,tables = [],[]
        page = dict(title=title, company=c.company_id, record=False if kind=='customer' else d,
            header=' · '.join([c.reference,c.partner_id.name,c.project_id.name,cur.name]),notes=notes,tables=tables)

        def table(label, headings, rows):
            tables.append((label,headings.split('|'),list(rows)))

        def money(x):
            return format_amount(env,x,cur)

        def num(x):
            return formatLang(env,x,digits=6).rstrip('0').rstrip('.,') if x else '0'

        def day(x):
            return format_date(env,fields.Date.to_date(x)) if x else '—'

        def moment(x):
            return format_datetime(env,fields.Datetime.to_datetime(x)) if x else '—'

        def schedule(line):
            return ', '.join(f'{num(q)} × {num(rate)}' for _,q,rate in json.loads(line.rate_schedule_snapshot)) or 'Omitted'

        if kind=='original':
            if c.approved_at:
                proof = c.evidence_ids.filtered(lambda x:x.operation=='approval')
                if len(proof)!=1 or digest(proof.snapshot)!=proof.digest:
                    raise UserError('Check original approval evidence.')
                data = json.loads(proof.snapshot)
                page['header'] = ' · '.join([data['reference'],data['customer']['name'],data['project']['name'],data['currency']['name']])
                notes.append(f"Approved · {data['approval_reference']} · {data['approver']['name']} · {moment(data['approved_at'])}")
            else:
                data = c._snapshot(fields.Datetime.now())
                notes.append('DRAFT · Unapproved')
            notes.append('Contract date '+day(data['contract_date']))
            for s in data['sections']:
                table(f"{s['code']} · {s['name']} · {money(s['subtotal'])}",'Item|Description|Quantity|Rate|Amount',
                    [(i['code'],i['name']+' '+(i['description'] or ''),num(i['quantity'])+' '+i['uom']['name'],
                      num(i['unit_rate']),money(i['amount'])) for i in data['items'] if i['section_id']==s['id']])
            table('Original BOQ','Basis|Total',[('Contract',money(data['total']))])
        elif kind in ('history','revised'):
            rev = d if kind=='history' else c.current_revision_id
            if not rev:
                raise UserError('Approve a baseline first.')
            rev.check_access('read')
            notes.append(rev.name+' · '+moment(rev.approved_at))
            changes = c.revision_ids.filtered(lambda r:r.revision_number<=rev.revision_number).source_variation_id
            table('Approved scope','Original|Additions|Deductions|Net change|Revised',[
                tuple(map(money,[rev.original_contract_amount,sum(changes.mapped('addition_amount')),
                    sum(changes.mapped('deduction_amount')),cur.round(rev.revised_contract_amount-rev.original_contract_amount),
                    rev.revised_contract_amount]))])
            table('Authority','Revision|Variation|Change',[(r.name,r.source_variation_id.reference,money(r.approved_variation_amount))
                for r in c.revision_ids if r.source_variation_id and r.source_variation_id in changes])
            rows = []
            for l in rev.line_ids:
                i = json.loads(l.identity_snapshot)
                rows.append((i['section_code']+' / '+i['code'],i['name']+' · '+i['uom']['name'],
                    num(l.work_item_id.quantity) if l.work_item_id.original_boq_item_id else '0',
                    num(l.authorized_quantity),schedule(l),money(l.authorized_amount)))
            table('Rate tranches','Section / item|Work|Original|Authorized|Quantity × rate|Amount',rows)
        elif kind=='comparison':
            d._validate()
            a,b = d.before_id,d.after_id
            if a.revision_number>=b.revision_number:
                raise UserError('Choose a later approved revision.')
            diff = cur.round(b.revised_contract_amount-a.revised_contract_amount)
            notes.append(f'{a.name} · {money(a.revised_contract_amount)} → {b.name} · {money(b.revised_contract_amount)} · Change {money(diff)}')
            old = {l.work_item_id.id:l for l in a.line_ids}
            rows,total = [],0
            for l in b.line_ids:
                prev = old.pop(l.work_item_id.id,None)
                qty = prev.authorized_quantity if prev else 0
                delta = l.authorized_quantity-qty
                value = cur.round(l.authorized_amount-(prev.authorized_amount if prev else 0))
                total += value
                if prev and prev.rate_schedule_snapshot==l.rate_schedule_snapshot and not delta and not value:
                    continue
                label = ('New' if not prev else 'Omitted' if l.omitted else 'Restored' if prev.omitted else
                         'Increase' if delta>0 else 'Reduction' if delta<0 else 'Rate change')
                rows.append((l.work_item_id.code+' · '+label,num(qty)+' → '+num(l.authorized_quantity),
                    num(delta),schedule(prev) if prev else '—',schedule(l),
                    money(prev.authorized_amount if prev else 0)+' → '+money(l.authorized_amount),money(value)))
            if old or cur.compare_amounts(total,diff):
                raise UserError('Revision differences do not reconcile.')
            table('Changed items','Work|Quantity|Change|Prior rates|New rates|Amounts|Difference',rows)
        elif kind=='measurement':
            notes.extend([f'{d.reference} · {d.measurement_type} · {d.state} · {day(d.measurement_date)}',
                f'{day(d.period_start)} – {day(d.period_end)} · {d.location_description} · Evidence {d.evidence_reference or "—"}',
                f'Verification · {d.verified_by_id.name or "—"} · {moment(d.verified_at)}',
                f'Approval · {d.approval_reference or "—"} · {d.approved_by_id.name or "—"} · {moment(d.approved_at)}'])
            rows = []
            for l in d.line_ids:
                i = json.loads(l.work_item_id.identity_snapshot)
                rows.append((i['code']+' '+(l.description or '')+' · '+i['uom']['name'],
                    num(i['quantity']),num(l.authorized_quantity),num(l.previous_approved_quantity),
                    num(l.current_quantity*(-1 if d.measurement_type=='correction' else 1)),
                    num(l.projected_cumulative_quantity),num(l.remaining_authorized_quantity),num(l.excess_quantity)))
            table('Approval quantities' if d.approved_at else 'Projected quantities',
                  'Work|Original|Authority|Prior|Change|Actual|Remaining|Excess',rows)
        elif kind in ('variation','customer'):
            v = json.loads(d.proposal_snapshot or d._proposal(d.proposal_version))
            notes.extend([f"{d.reference} · Version {v['version']} · {d.state} · {day(v['date'])}",
                          v['title'],v['description'] or '',f'Base · {d.base_revision_id.name or c.current_revision_id.name}',
                          'Client approval · '+moment(d.client_approved_at)])
            if kind!='customer':
                notes.extend([v['reason'], 'Internal approval · '+moment(d.internal_approved_at),
                              d.client_approval_reference or '', 'Stale proposal' if d.stale else ''])
            table('Scope','Work|Change|Previous schedule|Proposed schedule|Impact',[
                (x['identity']['code']+' '+x['identity']['name']+' · '+x['identity']['uom']['name'],x['kind'],
                 str(x['schedule']),str(x['proposed_schedule']),money(x['financial_impact'])) for x in v['lines']])
            table('Tax-exclusive','Before|Additions|Deductions|Net|Revised' if d.state=='approved' else
                  'Before|Additions|Deductions|Net|Proposed',[tuple(money(v[k]) for k in ('current','additions','deductions','net','proposed'))])
        elif kind=='certificate':
            notes.extend([f'{d.name} · {d.state} · {d.revision_id.name} · {day(d.period_start)} – {day(d.period_end)}',
                f'Approval · {d.approval_reference or "—"} · {d.approved_by_id.name or "—"} · {moment(d.approved_at)}',
                'Commercial certificate only. No tax invoice issued by this document.'])
            table('Reversal' if d.reversal else 'Certified work','Work / source|Rate|Prior qty|Current|Cumulative|Rounding|Amount',[
                (' · '.join(filter(None,[l.work_item_id.code,json.loads(l.work_item_id.identity_snapshot)['uom']['name'],
                    l.measurement_id.reference,l.variation_id.reference,l.reversal_source_id.certificate_id.name])),
                 num(l.rate),num(l.previous_qty),num(l.quantity),num(l.previous_qty+l.quantity),money(l.adjustment),money(l.amount))
                for l in d.line_ids])
            table('Certification','Previous|Current|Cumulative',[tuple(map(money,[d.previous_amount,d.amount,d.cumulative_amount]))])
        elif kind=='excess':
            notes.append('Responsible manager · '+c.manager_id.name)
            pending = c.variation_ids.filtered(lambda v:v.state in PENDING)
            rows = []
            for w in c.work_item_ids.filtered(lambda w:w.excess_quantity>0):
                sheets = w.event_ids.source_id.measurement_id
                rows.append((w.section_code+' / '+w.code+' '+w.uom_id.name,num(w.quantity),num(w.authorized_quantity),
                    num(w.measured_quantity),num(w.allocated_quantity),num(w.excess_quantity),
                    ', '.join(sheets.mapped('reference'))+' · '+moment(max(sheets.mapped('approved_at'))),
                    ', '.join(v.reference for v in pending if w in v.line_ids.work_item_id)))
            table('Unauthorized work' if rows else 'No excess work','Work|Original|Authority|Actual|Allocated|Excess|Measurement|Pending',rows)
        elif kind in FINANCIAL:
            values,bad = c._balances_now()
            notes.extend(['Current untaxed commercial balances · '+moment(fields.Datetime.now()),
                'Excludes payments and taxes. This statement is not an invoice.'])
            if bad:
                notes.append('RECONCILIATION REQUIRED · Available entitlement withheld. Review billing exceptions.')
            table('Current balances','Measure|Value',[(m['label'],m['value']) for m in c._indicators(values)])
            lines = c.segment_ids.filtered('active_segment')
            if kind=='running':
                table('Accounting history','Certificate|Document|Date|State|Allocation|Disposition|Untaxed',[
                    (a.certificate_id.name,a.sudo().move_id.name or 'Draft',day(a.sudo().move_id.date),
                     a.state,('#%s ← #%s'%(a.id,a.source_id.id)) if a.source_id else '#%s'%a.id,
                     a.disposition or ('Credit' if a.source_id else 'Invoice'),money(a.amount))
                    for a in c.segment_ids.billing_ids.sorted('id')])
            elif kind=='unbilled':
                table('Billing capacity','Certificate / days|Item / rate|Certified|Draft|Net billed|Held|Available|Amount',[
                    (f'{l.certificate_id.name} · {day(l.certificate_date)} · {(fields.Date.today()-l.certificate_id.approved_at.date()).days} d · {l.billing_officer_id.name or "Unassigned"}',
                     l.work_item_id.code+' · '+l.uom_id.name+' × '+num(l.rate),num(l.quantity),num(l.reserved_qty),
                     num(l.net_qty),num(l.held_qty), '—' if bad else num(l.available_qty),'—' if bad else money(l.available_amount))
                    for l in lines])
            else:
                if 'pending_additions' in values:
                    notes.append(f'Internal review {c.internal_count} · Client review {c.awaiting_count}')
                notes.extend(e.name for e in c.exception_ids if not e.resolved)
                for label,key in [('Section','section_code'),('Work item','work_item_id'),('Certificate','certificate_id')]:
                    table(label,label+'|Certified|Billed|Draft|Held|Available',[
                        (g if isinstance(g,str) else g.display_name,*(money(sum(part.mapped(k))) for k in
                        ('amount','net_amount','reserved_amount','held_amount')),'—' if bad else money(sum(part.mapped('available_amount'))))
                        for g,part in lines.grouped(key).items()])
        return page
