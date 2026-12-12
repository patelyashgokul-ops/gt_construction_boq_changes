# Copyright 2026 Golok Technology. License OPL-1.
import json
import math

from odoo import api, fields, models, Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tools import float_round

from .boq import Contract, Evidence, normalize, reject, role


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


class QuantityService(models.AbstractModel):
    _name = 'gt.boq.quantity.service'
    _description = 'Authoritative BOQ quantity resolver'

    def _invalidate(self):
        self.env['gt.boq.work.item'].invalidate_model(['pending_quantity', 'projected_excess_quantity'])
        self.env['gt.boq.item'].invalidate_model([
            'authorized_quantity', 'measured_quantity', 'pending_quantity', 'remaining_quantity',
            'excess_quantity', 'projected_excess_quantity', 'physical_progress', 'progress_applicable',
            'latest_measurement_date', 'quantity_status'])
        self.env['gt.boq.measurement.line'].invalidate_model([
            'original_quantity', 'authorized_quantity', 'previous_approved_quantity', 'projected_cumulative_quantity',
            'remaining_authorized_quantity', 'excess_quantity', 'incremental_excess_quantity',
            'excess_reduction_quantity', 'reference_unit_rate', 'indicative_value'])
        self.env['gt.boq.measurement'].invalidate_model(['has_excess_quantity', 'excess_item_count'])
        self.env['gt.boq.contract'].invalidate_model([
            'measurement_count', 'pending_measurement_count', 'correction_count', 'excess_item_count'])

    def _authorization(self, items):
        items.check_access('read')
        original = items._name == 'gt.boq.item'
        work = self.env['gt.boq.work.item'].search([
            ('original_boq_item_id', 'in', items.ids)]) if original else items
        result = {}
        work.mapped('authorized_quantity')
        for i in work:
            key = i.original_boq_item_id.id if original else i.id
            rates = {t.rate for t in i.tranche_ids if t.balance}
            result[key] = {**json.loads(i.identity_snapshot), 'authorized_quantity': i.authorized_quantity,
                           'unit_rate': next(iter(rates)) if len(rates) == 1 else 0.0,
                           'schedule': i.rate_schedule}
        if set(items.ids) - result.keys():
            raise ValidationError('Commercial identity missing. Check the contract migration status.')
        return result

    def _totals(self, items, pending=False):
        items.check_access('read')
        key = 'boq_item_id' if items._name == 'gt.boq.item' else 'work_item_id'
        domain = [(key, 'in', items.ids), ('measurement_id.state', 'in',
                  ['submitted', 'verified'] if pending else ['approved'])]
        grouped = self.env['gt.boq.measurement.line']._read_group(
            domain, [key, 'measurement_type'], ['current_quantity:sum'])
        result = dict.fromkeys(items.ids, 0.0)
        for item, kind, qty in grouped:
            result[item.id] += -qty if kind == 'correction' else qty
            if not math.isfinite(result[item.id]):
                raise ValidationError('Aggregated measured quantity exceeds the supported numeric range.')
        return result

    def _calculate(self, authorized, previous, current, correction=False):
        if not all(math.isfinite(q) for q in (authorized, previous, current, previous + current)):
            raise ValidationError('Quantity calculation exceeds the supported numeric range.')
        digits = self.env['decimal.precision'].precision_get('Product Unit')
        rounded = lambda q: float_round(q, precision_digits=digits)
        previous = rounded(previous)
        total = rounded(previous - current if correction else previous + current)
        excess = rounded(max(total - authorized, 0))
        delta = rounded(excess - max(previous - authorized, 0))
        return {'previous': previous, 'authorized': authorized, 'current': current,
                'cumulative': total, 'remaining': rounded(max(authorized - total, 0)),
                'excess': excess, 'incremental_excess': max(delta, 0),
                'excess_reduction': max(-delta, 0)}


class Measurement(models.Model):
    _name = 'gt.boq.measurement'
    _description = 'Site Measurement Sheet'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(required=True, default='Site Measurement')
    reference = fields.Char(readonly=True, required=True, default='New', copy=False, index=True)
    external_reference = fields.Char(copy=False, index=True)
    contract_id = fields.Many2one('gt.boq.contract', required=True, ondelete='restrict', index=True,
                                 domain="[('state', '=', 'active'), ('active', '=', True)]")
    company_id = fields.Many2one(related='contract_id.company_id', store=True, index=True)
    project_id = fields.Many2one(related='contract_id.project_id', store=True, index=True)
    partner_id = fields.Many2one(related='contract_id.partner_id', store=True, index=True)
    manager_id = fields.Many2one(related='contract_id.manager_id', store=True)
    currency_id = fields.Many2one(related='contract_id.currency_id', store=True)
    measurement_date = fields.Date(required=True, default=fields.Date.context_today)
    period_start = fields.Date(required=True, default=fields.Date.context_today)
    period_end = fields.Date(required=True, default=fields.Date.context_today)
    measurement_type = fields.Selection([('standard', 'Standard Measurement'), ('correction', 'Quantity Correction')],
                                        required=True, default='standard')
    location_description = fields.Text(required=True)
    prepared_by_id = fields.Many2one('res.users', required=True, readonly=True, copy=False, ondelete='restrict')
    submitted_by_id = fields.Many2one('res.users', readonly=True, copy=False, ondelete='restrict')
    submitted_at = fields.Datetime(readonly=True, copy=False)
    verified_by_id = fields.Many2one('res.users', readonly=True, copy=False, ondelete='restrict')
    verified_at = fields.Datetime(readonly=True, copy=False)
    approved_by_id = fields.Many2one('res.users', readonly=True, copy=False, ondelete='restrict')
    approved_at = fields.Datetime(readonly=True, copy=False)
    state = fields.Selection([(s, s.title()) for s in
                              ('draft', 'submitted', 'verified', 'approved', 'rejected', 'cancelled')],
                             required=True, default='draft', readonly=True, copy=False, tracking=True, index=True)
    line_ids = fields.One2many('gt.boq.measurement.line', 'measurement_id', copy=False)
    evidence_notes = fields.Text()
    evidence_reference = fields.Char(help='External supporting measurement evidence identifier, never a public evidence URL.')
    review_notes = fields.Text(copy=False)
    approval_reference = fields.Char(copy=False)
    return_reason = fields.Text(copy=False)
    rejection_reason = fields.Text(copy=False)
    correction_reason = fields.Text()
    excess_acknowledged = fields.Boolean(string='Excess is not commercially authorized', copy=False)
    has_excess_quantity = fields.Boolean(compute='_compute_excess', search='_search_excess')
    excess_item_count = fields.Integer(compute='_compute_excess')
    snapshot_version = fields.Integer(readonly=True, copy=False)
    approval_snapshot = fields.Text(readonly=True, copy=False)
    verification_snapshot = fields.Text(readonly=True, copy=False)
    approval_sequence = fields.Integer(readonly=True, copy=False, index=True)
    active = fields.Boolean(default=True)
    audit_ids = fields.One2many('gt.boq.evidence', 'measurement_id', readonly=True)

    _reference_unique = models.Constraint('UNIQUE(company_id, reference)', 'Measurement reference must be unique within company.')
    _external_unique = models.Constraint('UNIQUE(contract_id, external_reference)', 'External measurement reference already exists for this contract.')
    _technical = {'reference', 'state', 'prepared_by_id', 'submitted_by_id', 'submitted_at', 'verified_by_id',
                  'verified_at', 'approved_by_id', 'approved_at', 'snapshot_version', 'approval_snapshot',
                  'verification_snapshot', 'approval_sequence', 'audit_ids', 'company_id', 'project_id',
                  'partner_id', 'currency_id', 'manager_id', 'has_excess_quantity', 'excess_item_count'}
    _review = {'review_notes', 'approval_reference', 'return_reason', 'rejection_reason', 'excess_acknowledged'}

    def _lock(self):
        role(self.env, 'engineer', 'surveyor', 'manager')
        self.check_access('read')
        self.check_access('write')
        contracts = self.contract_id
        contracts._lock()
        contracts.project_id.check_access('read')
        self.invalidate_recordset()
        if self.contract_id != contracts:
            raise UserError('Measurement parent changed. Retry the operation.')
        self.line_ids.invalidate_recordset()
        # Touch the shared row even for child-only mutations. REPEATABLE READ
        # transactions must fail/retry instead of reading a stale ledger snapshot.
        # Site Engineers intentionally have no contract-write ACL. After real
        # measurement/parent authorization, elevate ONLY the protected version
        # counter update needed for PostgreSQL serialization (no business data).
        contracts.sudo()._touch_boq()
        return contracts

    def _draft(self):
        self._lock()
        self.check_access('write')
        role(self.env, 'engineer', 'surveyor')
        if any(m.state != 'draft' or m.prepared_by_id != self.env.user for m in self):
            raise AccessError('Only the preparer may edit their draft measurement.')

    def _validate(self, complete=False):
        for m in self:
            c = m.contract_id
            c.check_access('read')
            c.project_id.check_access('read')
            if c.state != 'active' or not c.active:
                raise ValidationError('Measurements require an active authorized contract.')
            if c.company_id not in self.env.companies or c.company_id not in self.env.user.company_ids:
                raise AccessError('Contract company is not authorized.')
            if not all((m.measurement_date, m.period_start, m.period_end)) or not (
                    m.period_start <= m.measurement_date <= m.period_end):
                raise ValidationError('Measurement date must belong to a valid reporting period.')
            if not (m.name or '').strip() or not (m.location_description or '').strip():
                raise ValidationError('Measurement name and descriptive site location are required.')
            if m.measurement_type == 'correction' and not (m.correction_reason or '').strip():
                raise ValidationError('A correction reason is required.')
            m._check_company()
            m.line_ids._validate()
            if complete:
                if not m.line_ids:
                    raise ValidationError('At least one intentionally entered measurement line is required.')
                attachments = self.env['ir.attachment'].search([('res_model', '=', m._name), ('res_id', '=', m.id)])
                if not (m.evidence_reference or '').strip() and not attachments:
                    raise ValidationError('Attach supporting evidence or supply an external evidence reference.')

    def _validate_input(self, vals):
        try:
            date, start, end = (fields.Date.to_date(vals.get(k)) for k in ('measurement_date', 'period_start', 'period_end'))
        except (TypeError, ValueError):
            raise ValidationError('Supply valid measurement and reporting dates.') from None
        if not all((date, start, end)) or not start <= date <= end:
            raise ValidationError('Measurement date must belong to a valid reporting period.')
        if not (vals.get('name') or '').strip() or not (vals.get('location_description') or '').strip():
            raise ValidationError('A name and descriptive site reference are required.')
        if vals.get('measurement_type') not in ('standard', 'correction'):
            raise ValidationError('Select a valid measurement type.')

    @api.model_create_multi
    def create(self, vals_list):
        role(self.env, 'engineer', 'surveyor')
        defaults = self.default_get(['contract_id', 'measurement_type', 'location_description', 'correction_reason', 'external_reference',
                                     'measurement_date', 'period_start', 'period_end', 'name'])
        prepared = []
        reject(self.env.context, {'default_' + f for f in self._technical | self._review})
        contracts = self.env['gt.boq.contract'].browse(sorted({
            v.get('contract_id', defaults.get('contract_id')) for v in vals_list
            if v.get('contract_id', defaults.get('contract_id'))}))
        contracts._lock()
        seen_external = set()
        for incoming in vals_list:
            reject(incoming, self._technical | self._review)
            vals = {**defaults, **incoming}
            self._validate_input(vals)
            c = self.env['gt.boq.contract'].browse(vals.get('contract_id')).exists()
            if not c:
                raise ValidationError('Select an authorized contract.')
            c.check_access('read')
            c.project_id.check_access('read')
            if c.company_id not in self.env.companies or c.company_id not in self.env.user.company_ids:
                raise AccessError('Company is not authorized.')
            # Consistent ordering: contract locks precede company sequence setup.
            c.company_id.lock_for_update()
            seq = self.env['ir.sequence'].sudo().search([
                ('code', '=', 'gt.boq.measurement'), ('company_id', '=', c.company_id.id)], limit=1)
            if not seq:
                seq = self.env['ir.sequence'].sudo().create({'name': 'Site measurements - %s' % c.company_id.name,
                    'code': 'gt.boq.measurement', 'company_id': c.company_id.id,
                    'prefix': 'MEAS/%s/' % c.company_id.id, 'padding': 6})
            vals.update(reference=seq._next(), prepared_by_id=self.env.uid, state='draft')
            vals['external_reference'] = normalize(vals.get('external_reference')) or False
            if vals['external_reference']:
                key = (c.id, vals['external_reference'])
                if key in seen_external or self.with_context(active_test=False).search_count([
                        ('contract_id', '=', c.id), ('external_reference', '=', key[1])]):
                    raise ValidationError('External measurement reference already exists for this contract.')
                seen_external.add(key)
            prepared.append(vals)
        contracts.sudo()._touch_boq()
        records = super().create(prepared)
        records._validate()
        records.check_access('read')
        self.env['gt.boq.quantity.service']._invalidate()
        return records

    def write(self, vals):
        reject(vals, self._technical)
        self._lock()
        self.check_access('write')
        if any(m.state in ('approved', 'cancelled', 'rejected') for m in self):
            raise AccessError('Historical measurements are immutable. Create a new sheet or correction.')
        if set(vals) & self._review:
            if set(vals) - self._review:
                raise AccessError('Review inputs must be edited separately from draft measurement data.')
            role(self.env, 'surveyor', 'manager')
            if {'approval_reference', 'excess_acknowledged'} & set(vals):
                role(self.env, 'manager')
            if any(m.state not in ('submitted', 'verified') for m in self):
                raise UserError('Review inputs may only be changed during review.')
        else:
            self._draft()
        if 'contract_id' in vals and any(m.contract_id.id != vals['contract_id'] for m in self):
            raise AccessError('Measurements cannot be moved between contracts.')
        vals = dict(vals)
        for m in self:
            self._validate_input({**{k: m[k] for k in ('measurement_date', 'period_start', 'period_end',
                'name', 'location_description', 'measurement_type')}, **vals})
        if 'external_reference' in vals:
            vals['external_reference'] = normalize(vals['external_reference']) or False
            if vals['external_reference']:
                for c in self.contract_id:
                    if len(self.filtered(lambda m: m.contract_id == c)) > 1 or self.with_context(active_test=False).search_count([
                            ('contract_id', '=', c.id), ('external_reference', '=', vals['external_reference']), ('id', 'not in', self.ids)]):
                        raise ValidationError('External measurement reference already exists for this contract.')
        result = super().write(vals)
        self._validate()
        self.env['gt.boq.quantity.service']._invalidate()
        return result

    def unlink(self):
        self._draft()
        if self.audit_ids:
            raise AccessError('Reviewed measurements must be preserved. Cancel the returned draft.')
        return super().unlink()

    def copy(self, default=None):
        self.ensure_one()
        self.check_access('read')
        if self.state != 'rejected':
            raise UserError('Only rejected measurements can be recreated as a fresh draft.')
        defaults = dict(default or {})
        reject(defaults, self._technical | {'line_ids', 'external_reference'})
        vals = {f: self[f] for f in ('name', 'measurement_date', 'period_start', 'period_end',
                'measurement_type', 'location_description', 'evidence_notes', 'evidence_reference', 'correction_reason')}
        vals.update(contract_id=self.contract_id.id, **defaults)
        vals['line_ids'] = [Command.create({'work_item_id': l.work_item_id.id, 'current_quantity': l.current_quantity,
            'work_location': l.work_location, 'measurement_method': l.measurement_method,
            'evidence_notes': l.evidence_notes, 'correction_source_line_id': l.correction_source_line_id.id}) for l in self.line_ids]
        return self.create(vals)

    def _projection(self):
        items = self.line_ids.work_item_id
        service = self.env['gt.boq.quantity.service']
        baseline = service._authorization(items)
        totals = service._totals(items)
        return {str(l.id): {**service._calculate(baseline[l.work_item_id.id]['authorized_quantity'], totals[l.work_item_id.id],
                   l.current_quantity, l.measurement_type == 'correction'),
                   'schedule': baseline[l.work_item_id.id]['schedule'],
                   'reference_rate': baseline[l.work_item_id.id]['unit_rate'],
                   'uom': baseline[l.work_item_id.id]['uom']} for l in self.line_ids}

    def _event(self, operation, reason, snapshot=None):
        for m in self:
            event = m.contract_id._audit('measurement_' + operation, reason,
                {'measurement_id': m.id, 'reference': m.reference, 'data': snapshot or {}})
            # Only this private, already authorized entry point can link audit history.
            super(Evidence, event).write({'measurement_id': m.id})
            m.message_post(body='%s: %s' % (operation, reason))

    def _activities(self, obligation=None):
        """Only module-owned activities; never clear unrelated user activities."""
        for m in self:
            existing = m.activity_ids.filtered(lambda a: a.automated and (a.summary or '').startswith('BOQ measurement: '))
            summary = 'BOQ measurement: ' + obligation if obligation else None
            if not obligation:
                existing.unlink()
                continue
            contract = m.contract_id
            def eligible(user):
                return user.active and not user.share and m.with_user(user).has_access('read')

            if obligation == 'Returned for correction':
                users = m.prepared_by_id.filtered(eligible)
            elif obligation == 'Verification required':
                users = contract.assigned_user_ids.filtered(lambda u: u.has_group(
                    'gt_construction_boq_changes.group_surveyor') and eligible(u))
            else:
                approval = obligation in ('Approval required', 'Correction approval required')

                def can_review(user):
                    return (not approval or user != m.prepared_by_id) and user.has_group(
                        'gt_construction_boq_changes.group_manager') and eligible(user)

                users = contract.manager_id.filtered(can_review) or contract.assigned_user_ids.filtered(can_review)
            if not users:
                raise ValidationError('Assign an authorized internal reviewer with measurement access.')
            existing.filtered(lambda a: a.summary != summary or a.user_id not in users).unlink()
            existing = existing.exists()
            for user in users:
                if not existing.filtered(lambda a: a.summary == summary and a.user_id == user):
                    m.activity_schedule('mail.mail_activity_data_todo', summary=summary, user_id=user.id)

    def _transition(self, expected, target, roles, reason):
        role(self.env, *roles)
        self._lock()
        self.check_access('write')
        if any(m.state not in expected for m in self):
            raise UserError('Invalid measurement state transition.')
        super().write({'state': target})
        self.env['gt.boq.quantity.service']._invalidate()
        self._event(target, reason)
        return True

    def action_submit(self):
        self._draft()
        self._validate(complete=True)
        self._transition({'draft'}, 'submitted', ('engineer', 'surveyor'), 'Submitted with measurement evidence')
        super().write({'submitted_by_id': self.env.uid, 'submitted_at': fields.Datetime.now()})
        for sheet in self:
            sheet.contract_id._stale(sheet.line_ids.work_item_id, omissions_only=True)
        self._activities('Verification required')
        return True

    def action_verify(self):
        role(self.env, 'surveyor')
        self._lock()
        self._validate(complete=True)
        if any(not (m.review_notes or '').strip() for m in self):
            raise ValidationError('Record verification notes before verification.')
        self._transition({'submitted'}, 'verified', ('surveyor',), 'Quantity and evidence verified')
        for m in self:
            super(Measurement, m).write({'verified_by_id': self.env.uid, 'verified_at': fields.Datetime.now(),
                                        'verification_snapshot': canonical(m._projection())})
            m._event('verification_snapshot', m.review_notes, m._projection())
        for m in self:
            m._activities('Correction approval required' if m.measurement_type == 'correction' else 'Approval required')
        return True

    def action_return(self):
        role(self.env, 'surveyor', 'manager')
        self._lock()
        for m in self:
            if not (m.return_reason or '').strip():
                raise ValidationError('A return reason is required.')
            m._transition({'submitted', 'verified'}, 'draft', ('surveyor', 'manager'), m.return_reason)
        super().write({'verification_snapshot': False, 'excess_acknowledged': False,
                       'approval_reference': False, 'review_notes': False})
        self._activities('Returned for correction')
        return True

    def action_reject(self):
        role(self.env, 'manager')
        self._lock()
        for m in self:
            if not (m.rejection_reason or '').strip():
                raise ValidationError('A rejection reason is required.')
            m._transition({'submitted', 'verified'}, 'rejected', ('manager',), m.rejection_reason)
        self._activities()
        return True

    def action_cancel(self):
        role(self.env, 'engineer', 'surveyor', 'manager')
        self._lock()
        for m in self:
            if not self.env.user.has_group('gt_construction_boq_changes.group_manager') and m.prepared_by_id != self.env.user:
                raise AccessError('Only the preparer or a Contract Manager may cancel.')
        self._transition({'draft', 'submitted', 'verified'}, 'cancelled', ('engineer', 'surveyor', 'manager'), 'Measurement cancelled')
        self._activities()
        return True

    def action_approve(self):
        role(self.env, 'manager')
        self._lock()
        self.check_access('write')
        if any(m.state != 'verified' for m in self):
            raise UserError('Only verified measurements can be approved once.')
        self._validate(complete=True)
        for m in self.sorted('id'):
            if m.prepared_by_id == self.env.user:
                raise AccessError('The preparer cannot approve their own measurement, regardless of roles.')
            if not (m.approval_reference or '').strip() or not (m.review_notes or '').strip():
                raise ValidationError('Approval reference and review notes are required.')
            projection = m._projection()
            if canonical(projection) != m.verification_snapshot:
                raise UserError('Quantities changed since verification. Return to draft and obtain renewed verification.')
            excess = any(v['excess'] > 0 for v in projection.values())
            if excess and not m.excess_acknowledged:
                raise ValidationError('Acknowledge that excess measured work is not commercially authorized.')
            last = self.with_context(active_test=False).search([
                ('contract_id', '=', m.contract_id.id), ('state', '=', 'approved')], order='approval_sequence desc', limit=1)
            sequence = last.approval_sequence + 1
            at = fields.Datetime.now()
            baseline = self.env['gt.boq.quantity.service']._authorization(m.line_ids.work_item_id)
            line_snapshots = []
            for l in m.line_ids.sorted('id'):
                q = projection[str(l.id)]
                b = baseline[l.work_item_id.id]
                approved = {'approved_quantity_snapshot': l.current_quantity,
                    'approved_authorized_quantity_snapshot': q['authorized'], 'approved_previous_quantity_snapshot': q['previous'],
                    'approved_cumulative_quantity_snapshot': q['cumulative'], 'approved_excess_quantity_snapshot': q['excess'],
                    'approved_reference_rate_snapshot': b['unit_rate'],
                    'approval_sequence': sequence}
                super(MeasurementLine, l).write(approved)
                line_snapshots.append({**q, 'line_id': l.id, 'item_id': l.boq_item_id.id, 'work_item_id': l.work_item_id.id, 'code': b['code'],
                    'description': l.description, 'baseline_description': b['description'], 'uom': b['uom'],
                    'product': b['product'], 'original': b['quantity'], 'reference_rate': b['unit_rate'],
                    'work_location': l.work_location, 'method': l.measurement_method, 'evidence_notes': l.evidence_notes,
                    'correction_source_line_id': l.correction_source_line_id.id})
            attachments = self.env['ir.attachment'].search([('res_model', '=', m._name), ('res_id', '=', m.id)])
            snapshot = {'version': 1, 'contract_id': m.contract_id.id, 'contract_reference': m.contract_id.reference,
                'company': {'id': m.company_id.id, 'name': m.company_id.name},
                'project': {'id': m.project_id.id, 'name': m.project_id.name},
                'customer': {'id': m.partner_id.id, 'name': m.partner_id.name},
                'measurement_id': m.id, 'reference': m.reference, 'external_reference': m.external_reference,
                'type': m.measurement_type, 'measurement_date': str(m.measurement_date),
                'period_start': str(m.period_start), 'period_end': str(m.period_end), 'location': m.location_description,
                'currency': {'id': m.currency_id.id, 'name': m.currency_id.name, 'rounding': m.currency_id.rounding},
                'prepared_by': m.prepared_by_id.id, 'verified_by': m.verified_by_id.id, 'verified_at': str(m.verified_at),
                'approved_by': self.env.uid, 'approved_at': str(at), 'approval_sequence': sequence,
                'evidence_reference': m.evidence_reference, 'evidence_notes': m.evidence_notes,
                'attachments': [{'id': a.id, 'name': a.name, 'checksum': a.checksum} for a in attachments.sorted('id')],
                'approval_reference': m.approval_reference, 'review_notes': m.review_notes,
                'correction_reason': m.correction_reason, 'excess_acknowledged': m.excess_acknowledged, 'lines': line_snapshots}
            super(Measurement, m).write({'state': 'approved', 'approved_by_id': self.env.uid, 'approved_at': at,
                'approval_sequence': sequence, 'snapshot_version': 1, 'approval_snapshot': canonical(snapshot)})
            self.env['gt.boq.allocation.event']._measure(m)
            m._event('correction_approved' if m.measurement_type == 'correction' else 'approved', m.review_notes, snapshot)
            if excess:
                m._event('excess_acknowledged', 'Factual excess only; no commercial authorization', projection)
            m._activities('Approved excess requires commercial review' if excess else None)
        self.env['gt.boq.quantity.service']._invalidate()
        # A later correction may resolve an older sheet's excess obligation.
        outstanding = self.search([('contract_id', 'in', self.contract_id.ids), ('state', '=', 'approved'),
            ('activity_ids.summary', '=', 'BOQ measurement: Approved excess requires commercial review')])
        outstanding.line_ids.work_item_id.mapped('excess_quantity')
        for m in outstanding:
            if not any(i.excess_quantity > 0 for i in m.line_ids.work_item_id):
                m._activities()
        return True

    @api.depends('line_ids.excess_quantity')
    @api.depends_context('uid')
    def _compute_excess(self):
        self.line_ids.mapped('excess_quantity')
        for m in self:
            count = len(m.line_ids.filtered(lambda l: l.excess_quantity > 0))
            m.has_excess_quantity = bool(count)
            m.excess_item_count = count

    def _search_excess(self, operator, value):
        # Odoo normalizes boolean comparisons to membership tests against True.
        if operator not in ('in', 'not in'):
            return NotImplemented
        ids = self.search([]).filtered('has_excess_quantity').ids
        return [('id', operator, ids)]

    def action_add_items(self):
        self.ensure_one()
        self._draft()
        if self.measurement_type != 'standard':
            raise UserError('Use the correction wizard to select an approved source line.')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.boq.add.items', 'view_mode': 'form',
                'target': 'new', 'context': {'default_measurement_id': self.id}}

    def action_correction(self):
        self.ensure_one()
        self.check_access('read')
        role(self.env, 'engineer', 'surveyor')
        if self.state != 'approved' or self.measurement_type != 'standard':
            raise UserError('Corrections require an approved standard measurement.')
        wizard = self.env['gt.boq.correction.wizard'].create({
            'measurement_id': self.id, 'source_line_id': self.line_ids[:1].id})
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.boq.correction.wizard', 'view_mode': 'form',
                'target': 'new', 'res_id': wizard.id}


class MeasurementLine(models.Model):
    _name = 'gt.boq.measurement.line'
    _description = 'Incremental Measured BOQ Work'
    _check_company_auto = True
    _order = 'id'

    measurement_id = fields.Many2one('gt.boq.measurement', required=True, ondelete='cascade', index=True)
    contract_id = fields.Many2one(related='measurement_id.contract_id', store=True, index=True)
    company_id = fields.Many2one(related='measurement_id.company_id', store=True, index=True)
    measurement_type = fields.Selection(related='measurement_id.measurement_type', store=True, index=True)
    measurement_state = fields.Selection(related='measurement_id.state', store=True, index=True)
    measurement_date = fields.Date(related='measurement_id.measurement_date', store=True, index=True)
    work_item_id = fields.Many2one('gt.boq.work.item', ondelete='restrict', index=True,
        domain="[('contract_id', '=', contract_id), ('omitted', '=', False)]")
    allocation_ids = fields.One2many('gt.boq.allocation.event', 'source_id', readonly=True)
    rate_schedule = fields.Char(related='work_item_id.rate_schedule', string='Live rate schedule')
    _work_unique = models.Constraint('UNIQUE(measurement_id, work_item_id)', 'Work item already measured.')
    boq_item_id = fields.Many2one('gt.boq.item', ondelete='restrict', index=True,
                                 domain="[('contract_id', '=', contract_id)]")
    section_id = fields.Many2one(related='work_item_id.section_id', store=True)
    product_id = fields.Many2one(related='work_item_id.product_id', store=True)
    uom_id = fields.Many2one(related='work_item_id.uom_id', store=True)
    currency_id = fields.Many2one(related='measurement_id.currency_id', store=True)
    description = fields.Text(readonly=True)
    work_location = fields.Char()
    measurement_method = fields.Char()
    current_quantity = fields.Float(required=True, digits='Product Unit')
    original_quantity = fields.Float(compute='_compute_quantities', digits='Product Unit')
    authorized_quantity = fields.Float(compute='_compute_quantities', digits='Product Unit')
    previous_approved_quantity = fields.Float(compute='_compute_quantities', digits='Product Unit')
    projected_cumulative_quantity = fields.Float(compute='_compute_quantities', digits='Product Unit')
    remaining_authorized_quantity = fields.Float(compute='_compute_quantities', digits='Product Unit')
    excess_quantity = fields.Float(compute='_compute_quantities', digits='Product Unit')
    incremental_excess_quantity = fields.Float(compute='_compute_quantities', digits='Product Unit')
    excess_reduction_quantity = fields.Float(compute='_compute_quantities', digits='Product Unit')
    reference_unit_rate = fields.Monetary(compute='_compute_quantities')
    indicative_value = fields.Monetary(compute='_compute_quantities', string='Indicative Measurement Value — Not Certified')
    correction_source_line_id = fields.Many2one('gt.boq.measurement.line', ondelete='restrict', index=True,
        domain="[('contract_id', '=', contract_id), ('work_item_id', '=', work_item_id), ('measurement_state', '=', 'approved'), ('measurement_type', '=', 'standard')]")
    evidence_notes = fields.Text()
    approval_sequence = fields.Integer(readonly=True, copy=False)
    approved_quantity_snapshot = fields.Float(readonly=True, copy=False, digits='Product Unit')
    approved_authorized_quantity_snapshot = fields.Float(readonly=True, copy=False, digits='Product Unit')
    approved_previous_quantity_snapshot = fields.Float(readonly=True, copy=False, digits='Product Unit')
    approved_cumulative_quantity_snapshot = fields.Float(readonly=True, copy=False, digits='Product Unit')
    approved_excess_quantity_snapshot = fields.Float(readonly=True, copy=False, digits='Product Unit')
    approved_reference_rate_snapshot = fields.Monetary(readonly=True, copy=False)
    _item_unique = models.Constraint('UNIQUE(measurement_id, boq_item_id)', 'A BOQ item can appear only once per sheet.')
    _quantity_positive = models.Constraint("CHECK(current_quantity > 0 AND current_quantity < 'Infinity'::float8)",
                                          'Measurement quantity must be strictly positive and finite.')
    _editable = {'measurement_id', 'work_item_id', 'boq_item_id', 'current_quantity', 'work_location', 'measurement_method',
                 'correction_source_line_id', 'evidence_notes'}

    def _resolve_preview(self):
        legacy = self.filtered(lambda l: not l.id and not l.work_item_id and l.boq_item_id)
        if legacy:
            mapping = {w.original_boq_item_id.id: w for w in self.env['gt.boq.work.item'].search(
                [('original_boq_item_id', 'in', legacy.boq_item_id.ids)])}
            for l in legacy:
                l.work_item_id = mapping.get(l.boq_item_id.id)

    @api.depends('boq_item_id', 'work_item_id', 'current_quantity', 'measurement_type', 'measurement_id.state',
                 'approved_previous_quantity_snapshot', 'approved_authorized_quantity_snapshot',
                 'approved_cumulative_quantity_snapshot', 'approved_excess_quantity_snapshot',
                 'approved_reference_rate_snapshot')
    @api.depends_context('uid')
    def _compute_quantities(self):
        self._resolve_preview()
        items = self.work_item_id
        service = self.env['gt.boq.quantity.service']
        baseline = service._authorization(items)
        totals = service._totals(items)
        for l in self:
            b = baseline.get(l.work_item_id.id, {})
            approved = l.measurement_id.state == 'approved'
            q = service._calculate(b.get('authorized_quantity', 0), totals.get(l.work_item_id.id, 0), l.current_quantity,
                                   l.measurement_type == 'correction')
            if approved:
                q.update(previous=l.approved_previous_quantity_snapshot,
                    authorized=l.approved_authorized_quantity_snapshot, cumulative=l.approved_cumulative_quantity_snapshot,
                    excess=l.approved_excess_quantity_snapshot)
                q['remaining'] = max(q['authorized'] - q['cumulative'], 0)
                delta = q['excess'] - max(q['previous'] - q['authorized'], 0)
                q.update(incremental_excess=max(delta, 0), excess_reduction=max(-delta, 0))
            l.original_quantity = b.get('quantity', 0)
            l.authorized_quantity = q['authorized']
            l.previous_approved_quantity = q['previous']
            l.projected_cumulative_quantity = q['cumulative']
            l.remaining_authorized_quantity = q['remaining']
            l.excess_quantity = q['excess']
            l.incremental_excess_quantity = q['incremental_excess']
            l.excess_reduction_quantity = q['excess_reduction']
            l.reference_unit_rate = l.approved_reference_rate_snapshot if approved else b.get('unit_rate', 0)
            capacity = max(min(q['cumulative'], q['authorized']) - min(q['previous'], q['authorized']), 0)
            l.indicative_value = capacity * l.reference_unit_rate

    def _validate(self):
        service = self.env['gt.boq.quantity.service']
        baseline = service._authorization(self.work_item_id)
        totals = service._totals(self.work_item_id)
        sources = self.correction_source_line_id
        corrections = self._read_group([('correction_source_line_id', 'in', sources.ids),
             ('measurement_state', '=', 'approved')], ['correction_source_line_id'], ['current_quantity:sum']) if sources else []
        corrected = {source.id: qty for source, qty in corrections}
        for l in self:
            l.work_item_id.check_access('read')
            if l.work_item_id.contract_id != l.contract_id:
                raise ValidationError('Measured BOQ item must belong to the sheet contract.')
            if l.work_item_id.omitted:
                raise ValidationError('Omitted work requires an approved restoration.')
            q = l.current_quantity
            if not math.isfinite(q) or q <= 0 or l.uom_id.compare(q, 0) <= 0:
                raise ValidationError('Measurement quantity must be positive and finite at UoM precision.')
            if abs(q - l.uom_id.round(q)) > 1e-9:
                raise ValidationError('Quantity exceeds the supported Product Unit precision.')
            source = l.correction_source_line_id
            if l.measurement_type == 'correction':
                source.check_access('read')
                if not source or source.measurement_state != 'approved' or source.measurement_type != 'standard':
                    raise ValidationError('Correction source must be an approved standard measurement line.')
                if source.contract_id != l.contract_id or source.work_item_id != l.work_item_id:
                    raise ValidationError('Correction source must match contract and BOQ item.')
                if l.measurement_state != 'approved':
                    remaining = source.approved_quantity_snapshot - corrected.get(source.id, 0)
                    if l.uom_id.compare(q, remaining) > 0 or l.uom_id.compare(totals[l.work_item_id.id] - q, 0) < 0:
                        raise ValidationError('Correction exceeds the remaining correctable source quantity.')
            elif source:
                raise ValidationError('Only correction sheets may reference a correction source.')
            if l.work_item_id.id not in baseline:
                raise ValidationError('No approved baseline for this item.')
            l._check_company()

    @api.model_create_multi
    def create(self, vals_list):
        reject(self.env.context, {'default_' + f for f in self._fields if f not in self._editable})
        defaults = self.default_get(['measurement_id', 'boq_item_id', 'work_item_id', 'current_quantity'])
        prepared = [{**defaults, **v} for v in vals_list]
        parents = self.env['gt.boq.measurement'].browse(sorted({v.get('measurement_id') for v in prepared if v.get('measurement_id')}))
        parents._draft()
        self.env['gt.boq.work.item']._resolve_input(prepared)
        items = self.env['gt.boq.work.item'].browse(sorted({v['work_item_id'] for v in prepared}))
        baseline = self.env['gt.boq.quantity.service']._authorization(items)
        seen = {(l.measurement_id.id, l.work_item_id.id) for l in parents.line_ids}
        for vals in prepared:
            reject(vals, set(self._fields) - self._editable)
            item = self.env['gt.boq.work.item'].browse(vals.get('work_item_id'))
            if not item or not vals.get('measurement_id'):
                raise ValidationError('Measurement sheet and approved BOQ item are required.')
            key = (vals['measurement_id'], item.id)
            if key in seen:
                raise ValidationError('A BOQ item can appear only once per measurement sheet.')
            seen.add(key)
            self._validate_numeric(vals.get('current_quantity', 0), item.uom_id)
            vals['description'] = baseline[item.id]['description'] or baseline[item.id]['name']
        records = super().create(prepared)
        records._validate()
        self.env['gt.boq.quantity.service']._invalidate()
        return records

    def _validate_numeric(self, value, uom):
        try:
            value = float(value)
        except (TypeError, ValueError):
            raise ValidationError('Measurement quantity must be numeric.') from None
        if not math.isfinite(value) or value <= 0:
            raise ValidationError('Measurement quantity must be positive and finite at UoM precision.')
        try:
            positive = uom.compare(value, 0) > 0
            rounded = uom.round(value)
        except (ValueError, OverflowError):
            raise ValidationError('Quantity exceeds the supported numeric precision range.') from None
        if not positive or not math.isfinite(rounded):
            raise ValidationError('Measurement quantity must be positive and finite at UoM precision.')
        if abs(value - rounded) > 1e-9:
            raise ValidationError('Quantity exceeds the supported Product Unit precision.')

    def write(self, vals):
        reject(vals, set(self._fields) - self._editable)
        self.check_access('write')
        parents = self.measurement_id
        parents._draft()
        self.invalidate_recordset()
        if self.measurement_id != parents or 'measurement_id' in vals or 'boq_item_id' in vals or 'work_item_id' in vals:
            raise AccessError('Measurement lines cannot be reparented or assigned another item.')
        if 'current_quantity' in vals:
            for uom in self.uom_id:
                self._validate_numeric(vals['current_quantity'], uom)
        result = super().write(vals)
        self._validate()
        self.env['gt.boq.quantity.service']._invalidate()
        return result

    def unlink(self):
        self.check_access('unlink')
        self.measurement_id._draft()
        result = super().unlink()
        self.env['gt.boq.quantity.service']._invalidate()
        return result

    def copy(self, default=None):
        raise AccessError('Use a fresh measurement sheet or the correction workflow.')


class MeasurementAudit(models.Model):
    _inherit = 'gt.boq.evidence'

    measurement_id = fields.Many2one('gt.boq.measurement', ondelete='restrict', index=True, readonly=True)

