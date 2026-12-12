# Copyright 2026 Golok Technology. License OPL-1.
from collections import defaultdict
from decimal import Decimal
from math import isfinite
from uuid import uuid4

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .boq import PREFIX, normalize, role
from .ledger import Frozen
from .measurement import canonical


def require(condition, message):
    if not condition:
        raise ValidationError(message)


def quantity(unit, q, available):
    require(isfinite(q) and q > 0 and abs(unit.round(q) - q) < 1e-10 and
            unit.round(q) > 0 and unit.compare(q, available) <= 0,
            f'Enter a positive quantity at unit precision within the remaining {available}.')


def window(record):
    return dict(type='ir.actions.act_window', res_model=record._name, res_id=record.id, view_mode='form')


def activity(record, key, title=None, group='manager', user=None):
    rec = record.sudo()
    prefix = f'BOQ {key} / '
    existing = rec.activity_ids.filtered(lambda a: a.automated and (a.summary or '').startswith(prefix))
    if not title:
        existing.unlink()
        return
    contract = rec if rec._name == 'gt.boq.contract' else rec.contract_id
    candidates = user or (contract.manager_id | contract.assigned_user_ids)
    eligible = candidates.filtered(lambda u: u.active and not u.share and
        u.has_group(PREFIX + 'group_' + group) and contract.company_id in u.company_ids and
        (key != 'review' or u != rec.prepared_by_id) and
        rec.with_user(u).with_company(contract.company_id).has_access('read') and
        (group != 'billing' or u.has_group('account.group_account_invoice')))
    existing.filtered(lambda a: a.user_id not in eligible or a.summary != prefix + title).unlink()
    if eligible and not existing.exists():
        rec.activity_schedule('mail.mail_activity_data_todo', summary=prefix + title, user_id=eligible[0].id)


class FinancialEvent(models.Model):
    _name = 'gt.boq.finance.event'
    _description = 'BOQ financial approval log'
    _inherit = 'gt.boq.frozen'
    _rec_name = 'operation'
    _order = 'id desc'

    operation = fields.Char(required=True)
    actor_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    occurred_at = fields.Datetime(default=fields.Datetime.now, required=True)
    certificate_id = fields.Many2one('gt.boq.certificate', index=True, ondelete='restrict')
    line_id = fields.Many2one('gt.boq.certificate.line', index=True, ondelete='restrict')
    allocation_id = fields.Many2one('gt.boq.billing.allocation', index=True, ondelete='restrict')
    move_id = fields.Many2one('account.move', index=True, ondelete='restrict')
    reason = fields.Text()
    previous_state = fields.Char()
    new_state = fields.Char()
    snapshot = fields.Text()
    quantity = fields.Float()
    amount = fields.Monetary()
    event_key = fields.Char(required=True)
    _unique_event = models.Constraint('UNIQUE(event_key)', 'Financial decision already recorded.')


class FinanceContract(models.Model):
    _inherit = 'gt.boq.contract'

    def _finance_lock(self):
        self._lock()
        self.project_id.check_access('read')
        self.sudo()._touch_boq()
        self.env.invalidate_all()
        self.check_access('read')
        for c in self:
            require(c.active and c.state == 'active' and c.current_revision_id and not c.commercial_issue,
                    'Select an active contract with a reconciled revision.')

    def _audit_finance(self, operation, certificate=None, line=None, allocation=None, **values):
        self.ensure_one()
        if allocation:
            line = allocation.certificate_line_id
            values.update(allocation_id=allocation.id, move_id=allocation.move_id.id,
                          quantity=allocation.quantity, amount=allocation.amount)
        if line:
            certificate = line.certificate_id
            values.update(line_id=line.id)
            if not allocation:
                values.update(quantity=line.quantity, amount=line.amount)
        if certificate:
            values.update(certificate_id=certificate.id)
        values.setdefault('event_key', uuid4().hex)
        return self.env['gt.boq.finance.event']._insert(dict(values, contract_id=self.id,
            actor_id=self.env.uid, operation=operation))


class Capacity(models.Model):
    _inherit = 'gt.boq.allocation.event'

    certification_ids = fields.One2many('gt.boq.certificate.line', 'allocation_event_id')
    certified = fields.Float(compute='_capacity', digits='Product Unit')
    held = fields.Float(compute='_capacity', digits='Product Unit')
    certifiable = fields.Float(compute='_capacity', digits='Product Unit')

    @api.depends('net_allocated', 'certification_ids.certificate_id.state', 'certification_ids.history_ids')
    def _capacity(self):
        for e in self:
            lines = e.certification_ids.filtered(lambda l: l.certificate_id.state == 'approved')
            rounded = e.work_item_id.uom_id.round
            e.certified = rounded(sum(lines.mapped('quantity')))
            e.held = rounded(-sum(lines.filtered('on_hold').mapped('quantity')))
            e.certifiable = rounded(e.net_allocated - e.certified - e.held)

    def _append(self, revision, prefix, rows):
        for row in rows:
            if row.get('allocated', 0) < 0:
                event = self.browse(row['reversed_id'])
                unit = event.work_item_id.uom_id
                requested = -row['allocated']
                if unit.compare(requested, event.certifiable) > 0 and event.held:
                    # Only a manager-approved correction against this exact allocation
                    # can retire a complete physical hold. Never skip a rate segment.
                    role(self.env, 'manager')
                    correction = self.env['gt.boq.measurement.line'].browse(row['correction_id'])
                    require(correction.correction_source_line_id == event.source_id and
                            correction.measurement_state == 'approved', 'Approve the source correction first.')
                    for held in event.certification_ids.filtered('on_hold').sorted('approval_order'):
                        if unit.compare(requested, event.certifiable) <= 0:
                            break
                        require(unit.compare(requested - event.certifiable, -held.quantity) >= 0,
                                'Review this hold before applying a partial correction.')
                        event.contract_id._audit_finance('resolved', line=held,
                            reason='Measurement correction ' + correction.measurement_id.reference,
                            event_key=f'hold/{held.id}')
                        activity(held.certificate_id,'hold')
                quantity(unit, requested, event.certifiable)
        return super()._append(revision, prefix, rows)


class Certificate(models.Model):
    _name = 'gt.boq.certificate'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Progress certificate'
    _order = 'id desc'
    _mail_post_access = 'read'

    name = fields.Char(required=True)
    contract_id = fields.Many2one('gt.boq.contract', required=True, index=True, ondelete='restrict')
    company_id = fields.Many2one(related='contract_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='contract_id.currency_id', store=True)
    partner_id = fields.Many2one(related='contract_id.partner_id')
    project_id = fields.Many2one(related='contract_id.project_id')
    revision_id = fields.Many2one('gt.boq.revision', required=True, ondelete='restrict')
    external_reference = fields.Char()
    certificate_date = fields.Date(required=True)
    period_start = fields.Date(required=True)
    period_end = fields.Date(required=True)
    reversal = fields.Boolean()
    evidence = fields.Text(required=True)
    prepared_by_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    submitted_by_id = fields.Many2one('res.users', ondelete='restrict')
    submitted_at = fields.Datetime()
    approved_by_id = fields.Many2one('res.users', ondelete='restrict')
    approved_at = fields.Datetime()
    approval_reference = fields.Char()
    notes = fields.Text()
    state = fields.Selection([(s, s.title()) for s in ('draft','submitted','approved','rejected','cancelled')],
                             default='draft', required=True, index=True)
    line_ids = fields.One2many('gt.boq.certificate.line', 'certificate_id')
    history_ids = fields.One2many('gt.boq.finance.event', 'certificate_id')
    review_snapshot = fields.Text()
    approval_snapshot = fields.Text()
    previous_amount = fields.Monetary()
    amount = fields.Monetary()
    cumulative_amount = fields.Monetary()
    _external = models.Constraint('UNIQUE(contract_id,external_reference)', 'Duplicate external reference.')
    _number = models.Constraint('UNIQUE(company_id,name)', 'Duplicate certificate number.')

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError('Use Create Progress Certificate.')

    def write(self, vals):
        raise AccessError('Use the certificate workflow.')

    def unlink(self):
        raise AccessError('Retain the certificate history.')

    def copy(self, default=None):
        raise AccessError('Create a new certificate from eligible allocations.')

    def _prepare(self, contract, entries, dates, evidence, external=None, reverse=None):
        role(self.env, 'manager' if reverse else 'surveyor')
        contract._finance_lock()
        external = normalize(external) or False
        require(not external or not self.search_count([('contract_id','=',contract.id),
            ('external_reference','=',external)]), 'Duplicate external reference.')
        require(entries and len(entries) == len({e.id for e, q in entries}), 'Select distinct allocations.')
        require(evidence and evidence.strip(), 'Document supporting evidence.')
        if reverse:
            reverse.check_access('read')
            require(entries == [(reverse.allocation_event_id, reverse.quantity)], 'Reverse one complete line.')
        vals = dict(dates, contract_id=contract.id, revision_id=contract.current_revision_id.id,
            name=f'PC/{contract.company_id.id}/{uuid4().hex[:12].upper()}',
            external_reference=external, prepared_by_id=self.env.uid, evidence=evidence, reversal=bool(reverse))
        cert = super(Certificate, self.sudo().with_context({})).create(vals).with_env(self.env)
        events = self.env['gt.boq.allocation.event'].browse([e.id for e, q in entries])
        events.check_access('read')
        records = []
        for e, q in entries:
            require(e.contract_id == contract and e.allocated > 0, 'Choose a positive contract allocation.')
            quantity(e.work_item_id.uom_id, q, e.net_allocated if reverse else e.certifiable)
            records.append(dict(contract_id=contract.id, certificate_id=cert.id, allocation_event_id=e.id,
                quantity=-q if reverse else q, reversal_source_id=reverse.id if reverse else False))
        self.env['gt.boq.certificate.line']._insert(records)
        cert._calculate(True)
        contract._audit_finance('created', cert, new_state='draft', amount=cert.amount)
        return cert

    def _calculate(self, save=False):
        c, cur = self.contract_id, self.currency_id
        self.line_ids.allocation_event_id.check_access('read')
        self.line_ids.allocation_event_id.source_id.check_access('read')
        require(self.period_start <= self.period_end <= self.certificate_date and self.line_ids,
                'Check the reporting period, certificate date and selected allocations.')
        history = self.env['gt.boq.certificate.line'].search([
            ('contract_id','=',c.id), ('certificate_id.state','=','approved')], order='approval_order,id')
        raw, latest = defaultdict(Decimal), {}
        for old in history:
            raw[old.work_item_id.id] += Decimal(str(old.quantity)) * Decimal(str(old.rate))
            if old.active_segment:
                latest[old.work_item_id.id] = old
        previous = cur.round(sum(history.mapped('amount')))
        details, total = [], 0
        for line in self.line_ids.sorted('id'):
            e, w, source = line.allocation_event_id, line.work_item_id, line.reversal_source_id
            require(e.contract_id == c and e.source_id.measurement_state == 'approved' and
                    e.source_id.measurement_date <= self.period_end and e.tranche_id.work_item_id == w and
                    e.source_id.work_item_id == w and e.certifiable >= 0 and e.rate >= 0 and isfinite(e.rate),
                    'Invalid measurement, rate or allocation for this period.')
            if self.reversal:
                require(source and source == latest.get(w.id) and source.quantity == -line.quantity and
                        source.allocation_event_id == e, 'Reverse the latest active item segment first.')
                require(not source.reserved_qty and not source.net_qty and not source.net_amount and
                        not source.billing_ids.filtered(lambda a: a.move_id.state == 'draft' or
                            (a.move_id.state == 'posted' and a.source_id and a.disposition not in ('review','release'))),
                        'Cancel drafts, credit invoices and resolve dispositions before reversal.')
            else:
                quantity(w.uom_id, line.quantity, e.certifiable)
            before = raw[w.id]
            change = Decimal(str(line.quantity)) * Decimal(str(e.rate))
            raw[w.id] += change
            start, end = cur.round(float(before)), cur.round(float(raw[w.id]))
            value = cur.round(end - start)
            require(not source or value == -source.amount, 'Reversal would change prior rounding.')
            total += value
            amounts = dict(previous_raw=float(before), raw_amount=float(change), previous_rounded=start,
                cumulative_rounded=end, amount=value, adjustment=cur.round(value-cur.round(float(change))),
                previous_qty=e.certified, available_at_review=e.certifiable)
            if save:
                super(Frozen, line.sudo()).write(amounts)
            details.append(dict(amounts, line=line.id, source=source.id, allocation=e.id,
                description=w.description, code=w.code, section=w.section_code, name=w.name,
                measurement_reference=e.source_id.measurement_id.reference, rate_revision=e.origin_revision_id.id,
                net=e.net_allocated, held=e.held, measurement=e.source_id.id, item=w.id, product=w.product_id.id,
                unit=w.uom_id.id, tranche=e.tranche_id.id, rate=e.rate, variation=e.origin_variation_id.id,
                revision=e.revision_id.id, quantity=line.quantity))
        totals = dict(previous_amount=previous, amount=cur.round(total), cumulative_amount=cur.round(previous+total))
        if save:
            super(Certificate, self.sudo()).write(dict(totals, revision_id=c.current_revision_id.id))
        return canonical(dict(totals, lines=details, version=1, contract=c.id, company=c.company_id.id,
            customer=c.partner_id.id, project=c.project_id.id, currency=cur.id, precision=cur.rounding,
            preparer=self.prepared_by_id.id, revision=c.current_revision_id.id, evidence=self.evidence,
            period=[str(self.period_start),str(self.period_end)], date=str(self.certificate_date),
            reference=self.name, external=self.external_reference))

    def _transition(self, target, reason='', reference=''):
        self.ensure_one()
        self.check_access('read')
        c = self.contract_id
        c._finance_lock()
        prev = self.state
        role(self.env, 'manager' if self.reversal or target not in ('submitted','cancelled') else 'surveyor')
        now = fields.Datetime.now()
        vals = dict(state=target)
        if target == 'submitted':
            require(prev == 'draft' and self.prepared_by_id == self.env.user, 'Only the preparer may submit a draft.')
            vals.update(review_snapshot=self._calculate(True), submitted_at=now, submitted_by_id=self.env.uid)
        elif target == 'cancelled':
            require(prev in ('draft','submitted') and self.prepared_by_id == self.env.user, 'Cannot cancel.')
        else:
            require(prev == 'submitted' and reason.strip(), 'Review a submitted certificate and enter notes.')
            if target == 'approved':
                require(self.prepared_by_id != self.env.user and reference.strip(), 'Independent approval and reference required.')
                require(self._calculate() == self.review_snapshot, 'Stale review. Return and resubmit.')
                vals.update(approved_at=now, approved_by_id=self.env.uid, approval_reference=reference, notes=reason,
                    approval_snapshot=canonical(dict(review=self.review_snapshot, actor=self.env.uid,
                        approved=str(now), reference=reference, notes=reason)))
        super(Certificate, self.sudo()).write(vals)
        log = c._audit_finance(target, self, previous_state=prev, new_state=target, reason=reason,
            amount=self.amount, snapshot=vals.get('approval_snapshot') or self.review_snapshot)
        activity(self, 'review', ('Review reversal' if self.reversal else 'Approve certificate')
                 if target == 'submitted' else None)
        activity(self, 'feedback', 'Review decision' if target in ('draft','rejected') else None,
                 'manager' if self.reversal else 'surveyor', self.prepared_by_id)
        if target == 'approved':
            super(Frozen, self.line_ids.sudo()).write({'approval_order': log.id})
            if self.reversal:
                c._audit_finance('recertification hold', line=self.line_ids, reason=self.evidence)
                activity(self, 'hold', 'Review recertification hold')
                for a in self.line_ids.reversal_source_id.billing_ids.filtered(lambda a: a.disposition == 'review'):
                    c._audit_finance('consumed', allocation=a, previous_state='review',
                                     new_state='consumed', reason=self.name, event_key=f'consumed/{a.id}')
                    activity(c, f'credit {a.id}')
                self.line_ids.reversal_source_id.certificate_id._remind()
            self._remind()
        return True

    def _remind(self):
        for cert in self:
            activity(cert, 'unbilled', 'Certified work available for billing' if any(
                cert.line_ids.mapped('available_amount')) else None, 'billing')

    def action_submit(self):
        with self.env.cr.savepoint():
            return self._transition('submitted')

    def action_cancel(self):
        with self.env.cr.savepoint():
            return self._transition('cancelled')


class CertificateLine(models.Model):
    _name = 'gt.boq.certificate.line'
    _inherit = 'gt.boq.frozen'
    _description = 'Certified allocation segment'
    _rec_name = 'certificate_id'
    _order = 'id'

    certificate_id = fields.Many2one('gt.boq.certificate', required=True, ondelete='restrict', index=True)
    project_id = fields.Many2one(related='contract_id.project_id')
    partner_id = fields.Many2one(related='contract_id.partner_id')
    certificate_date = fields.Date(related='certificate_id.certificate_date')
    allocation_event_id = fields.Many2one('gt.boq.allocation.event', required=True, ondelete='restrict', index=True)
    work_item_id = fields.Many2one(related='allocation_event_id.work_item_id', store=True, index=True)
    section_code = fields.Char(related='work_item_id.section_code')
    measurement_id = fields.Many2one(related='allocation_event_id.source_id.measurement_id')
    tranche_id = fields.Many2one(related='allocation_event_id.tranche_id')
    variation_id = fields.Many2one(related='allocation_event_id.origin_variation_id')
    product_id = fields.Many2one(related='work_item_id.product_id')
    uom_id = fields.Many2one(related='work_item_id.uom_id')
    reversal_source_id = fields.Many2one('gt.boq.certificate.line', index=True, ondelete='restrict')
    reversal_ids = fields.One2many('gt.boq.certificate.line', 'reversal_source_id')
    history_ids = fields.One2many('gt.boq.finance.event','line_id')
    billing_ids = fields.One2many('gt.boq.billing.allocation','certificate_line_id')
    approval_order = fields.Integer(index=True)
    quantity = fields.Float(digits='Product Unit', required=True)
    previous_qty = fields.Float()
    available_at_review = fields.Float()
    rate = fields.Float(related='allocation_event_id.rate')
    previous_raw = fields.Float()
    raw_amount = fields.Float()
    previous_rounded = fields.Monetary()
    cumulative_rounded = fields.Monetary()
    adjustment = fields.Monetary()
    amount = fields.Monetary()
    on_hold = fields.Boolean(compute='_status', search='_search_hold')
    active_segment = fields.Boolean(compute='_status')
    reserved_qty = fields.Float(compute='_balances')
    posted_qty = fields.Float(compute='_balances')
    credited_qty = fields.Float(compute='_balances')
    net_qty = fields.Float(compute='_balances')
    held_qty = fields.Float(compute='_balances')
    available_qty = fields.Float(compute='_balances')
    reserved_amount = fields.Monetary(compute='_balances')
    posted_amount = fields.Monetary(compute='_balances')
    credited_amount = fields.Monetary(compute='_balances')
    net_amount = fields.Monetary(compute='_balances')
    held_amount = fields.Monetary(compute='_balances')
    available_amount = fields.Monetary(compute='_balances')
    status = fields.Char(compute='_balances', search='_search_status')
    age_days = fields.Integer(compute='_balances')
    billing_officer_id = fields.Many2one('res.users', compute='_officer')
    _source = models.Constraint('UNIQUE(certificate_id,allocation_event_id)', 'Duplicate allocation.')

    @api.depends('certificate_id.activity_ids.user_id')
    def _officer(self):
        for line in self:
            task = line.certificate_id.sudo().activity_ids.filtered(
                lambda a: (a.summary or '').startswith('BOQ unbilled / '))
            line.billing_officer_id = task[:1].user_id

    @api.depends('certificate_id.state','history_ids','reversal_ids.certificate_id.state')
    def _status(self):
        for l in self:
            approved = l.certificate_id.state == 'approved'
            l.active_segment = approved and not l.reversal_source_id and 'approved' not in l.reversal_ids.mapped('certificate_id.state')
            l.on_hold = approved and bool(l.reversal_source_id) and 'resolved' not in l.sudo().history_ids.mapped('operation')

    def _search_hold(self, operator, value):
        if operator not in ('in','not in'):
            return NotImplemented
        return [('id',operator,self.search([('quantity','<',0)]).filtered('on_hold').ids)]

    def _search_status(self, operator, value):
        if operator not in ('in','not in'):
            return NotImplemented
        return [('id', operator, self.search([('certificate_id.state','=','approved')]).filtered(
            lambda l: bool(set(l.status.split()) & set(value))).ids)]

    @api.depends('active_segment','amount','billing_ids.move_id.state','billing_ids.history_ids')
    def _balances(self):
        for l in self:
            rows = l.sudo().billing_ids.filtered(lambda a: a.move_id.state != 'cancel')
            posted = rows.filtered(lambda a: a.move_id.state == 'posted')
            credits = posted.filtered('source_id')
            buckets = dict(reserved=(rows-posted).filtered(lambda a: not a.source_id), posted=posted-credits,
                           credited=credits, held=credits.filtered(lambda a: a.disposition != 'release' and l.active_segment))
            for suffix, field, rounded in [('qty','quantity',l.uom_id.round),('amount','amount',l.currency_id.round)]:
                for name, records in buckets.items():
                    l[name+'_'+suffix] = rounded(sum(records.mapped(field)))
                net = rounded(l['posted_'+suffix] - l['credited_'+suffix])
                available = rounded((l[field] if l.active_segment else 0) - net -
                                    l['reserved_'+suffix] - l['held_'+suffix])
                l['net_'+suffix], l['available_'+suffix] = net, available
            l.age_days = (fields.Date.today()-l.certificate_date).days
            l.status = ' '.join(k for k, v in dict(available=l.available_qty > 0, partial=l.net_qty and l.available_qty,
                billed=l.active_segment and l.net_qty == l.quantity, pending=l.reserved_qty, hold=l.held_qty,
                exception=min(l.net_qty,l.net_amount,l.available_qty,l.available_amount)<0).items() if v)

