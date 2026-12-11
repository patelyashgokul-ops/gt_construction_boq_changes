# Copyright 2026 Golok Technology. License OPL-1.
import hashlib
import json
import math
import unicodedata

from odoo import api, fields, models, Command
from odoo.exceptions import AccessError, UserError, ValidationError

PREFIX = 'gt_construction_boq_changes.'


def normalize(value):
    return unicodedata.normalize('NFKC', value or '').strip().upper()


def role(env, *names):
    if not env.user.has_group('base.group_user') or not any(
            env.user.has_group(PREFIX + 'group_' + name) for name in names):
        raise AccessError('Your BOQ role does not permit this operation.')


def reject(values, names):
    if set(values) & set(names):
        raise AccessError('Computed, workflow and approval fields cannot be supplied by callers.')


class Contract(models.Model):
    _name = 'gt.boq.contract'
    _description = 'Construction BOQ Contract'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _check_company_auto = True
    _order = 'id desc'

    name = fields.Char(required=True, tracking=True)
    reference = fields.Char(required=True, readonly=True, copy=False, default='New', index=True)
    company_id = fields.Many2one('res.company', required=True, default=lambda s: s.env.company, index=True)
    partner_id = fields.Many2one('res.partner', required=True, check_company=True, ondelete='restrict')
    project_id = fields.Many2one('project.project', required=True, check_company=True, ondelete='restrict')
    sale_order_id = fields.Many2one('sale.order', check_company=True, ondelete='restrict',
                                   help='Reference only. No sales orders or invoices are changed.')
    currency_id = fields.Many2one('res.currency', required=True, default=lambda s: s.env.company.currency_id)
    contract_date = fields.Date(required=True, default=fields.Date.context_today)
    start_date = fields.Date(required=True)
    expected_end_date = fields.Date(required=True)
    manager_id = fields.Many2one('res.users', required=True, default=lambda s: s.env.user, ondelete='restrict')
    assigned_user_ids = fields.Many2many('res.users', string='Assigned Users', default=lambda s: s.env.user)
    description = fields.Text()
    state = fields.Selection([('draft', 'Draft'), ('under_review', 'Under Review'),
                              ('active', 'Active'), ('cancelled', 'Cancelled')],
                             required=True, default='draft', readonly=True, copy=False, tracking=True)
    section_ids = fields.One2many('gt.boq.section', 'contract_id', copy=False)
    item_ids = fields.One2many('gt.boq.item', 'contract_id', copy=False)
    original_amount = fields.Monetary(compute='_compute_amount', store=True)
    approved_by_id = fields.Many2one('res.users', readonly=True, copy=False, ondelete='restrict')
    approved_at = fields.Datetime(readonly=True, copy=False)
    approval_reference = fields.Char(copy=False)
    approval_notes = fields.Text(copy=False)
    review_reason = fields.Text(copy=False)
    evidence_ids = fields.One2many('gt.boq.evidence', 'contract_id', readonly=True, copy=False)
    item_count = fields.Integer(compute='_compute_amount', store=True)
    active = fields.Boolean(default=True)
    mutation_version = fields.Integer(default=0, readonly=True, copy=False)

    _reference_unique = models.Constraint('UNIQUE(company_id, reference)', 'Contract reference must be unique within the company.')
    _technical = {'mutation_version', 'reference', 'state', 'original_amount', 'item_count', 'approved_by_id', 'approved_at', 'evidence_ids'}
    _workflow_input = {'approval_reference', 'approval_notes', 'review_reason'}

    @api.depends('item_ids.amount')
    def _compute_amount(self):
        for record in self:
            record.original_amount = sum(record.item_ids.mapped('amount'))
            record.item_count = len(record.item_ids)

    def _lock(self):
        self.check_access('read')
        self.sorted('id').lock_for_update()
        # An earlier read in this transaction must never authorize a later mutation.
        self.invalidate_recordset()
        self.check_access('read')
        self.section_ids.invalidate_recordset()
        self.item_ids.invalidate_recordset()
        for record in self:
            if record.company_id not in self.env.user.company_ids:
                raise AccessError('Company is not authorized.')

    def _touch_boq(self):
        # Called only with the parent lock held and draft mutation authorized.
        # Updating the row is essential under PostgreSQL REPEATABLE READ: even
        # zero-value child edits must invalidate an older approval transaction.
        for record in self:
            super(Contract, record).write({'mutation_version': record.mutation_version + 1})

    def _draft(self):
        self._lock()
        role(self.env, 'surveyor')
        if any(record.state != 'draft' for record in self):
            raise UserError('Original BOQ data can only be changed in draft.')

    def _validate(self, complete=False):
        for record in self:
            if record.company_id not in self.env.user.company_ids:
                raise AccessError('Company is not authorized.')
            if not record.name or not record.name.strip():
                raise ValidationError('Contract name is required.')
            if not all((record.partner_id, record.project_id, record.currency_id,
                        record.contract_date, record.start_date, record.expected_end_date, record.manager_id)):
                raise ValidationError('Customer, project, currency, manager and all contract dates are required.')
            if record.contract_date > record.start_date or record.start_date > record.expected_end_date:
                raise ValidationError('Dates must follow contract date, start date, expected end date.')
            for related in (record.partner_id, record.project_id, record.sale_order_id):
                if related:
                    related.check_access('read')
                    if related.company_id and related.company_id != record.company_id:
                        raise ValidationError('Related records must belong to the contract company or be shared.')
            if record.project_id.partner_id and record.project_id.partner_id.commercial_partner_id != record.partner_id.commercial_partner_id:
                raise ValidationError('Project customer must match contract customer.')
            order = record.sale_order_id
            if order and (order.partner_id.commercial_partner_id != record.partner_id.commercial_partner_id or order.currency_id != record.currency_id):
                raise ValidationError('Sales order customer and currency must match the contract.')
            for user in record.manager_id | record.assigned_user_ids:
                if user.share or record.company_id not in user.company_ids:
                    raise ValidationError('Assigned users must be internal users authorized for the company.')
            record._check_company()
            if complete:
                record.section_ids._validate()
                record.item_ids._validate()
                if not record.item_ids:
                    raise ValidationError('At least one valid BOQ item is required.')
                # Schedule recomputation through the ORM's protected compute path.
                # Calling compute methods directly would look like a caller write.
                record.item_ids.modified(['quantity', 'unit_rate', 'currency_id'])
                record.item_ids.flush_recordset(['amount'])
                record.section_ids.flush_recordset(['subtotal'])
                record.flush_recordset(['original_amount'])
                if not math.isfinite(record.original_amount):
                    raise ValidationError('Contract total must be finite.')

    @api.model_create_multi
    def create(self, vals_list):
        role(self.env, 'surveyor')
        prepared = []
        for incoming in vals_list:
            vals = dict(incoming)
            reject(vals, self._technical)
            reject(self.env.context, {'default_' + f for f in self._technical})
            company = self.env['res.company'].browse(vals.get('company_id', self.env.company.id))
            if company not in self.env.user.company_ids or company not in self.env.companies:
                raise AccessError('Company is not authorized.')
            # Serialize lazy sequence setup. Elevation is limited to this company-specific
            # sequence after role/company authorization; users need no configuration ACL.
            company.lock_for_update()
            seq = self.env['ir.sequence'].sudo().search([
                ('code', '=', 'gt.boq.contract'), ('company_id', '=', company.id)], limit=1)
            if not seq:
                seq = self.env['ir.sequence'].sudo().create({
                    'name': 'Construction BOQ - %s' % company.name,
                    'code': 'gt.boq.contract', 'company_id': company.id,
                    'prefix': 'BOQ/%s/' % company.id, 'padding': 6})
            vals['reference'] = seq._next()
            vals.update(state='draft', approved_by_id=False, approved_at=False, mutation_version=0)
            vals.setdefault('assigned_user_ids', [Command.link(self.env.uid)])
            prepared.append(vals)
        records = super().create(prepared)
        records._validate()
        records.check_access('read')
        records._audit('created', 'Contract created')
        return records

    def write(self, vals):
        reject(vals, self._technical)
        self._lock()
        self.check_access('write')
        if set(vals) <= self._workflow_input:
            role(self.env, 'manager')
            if any(r.state != 'under_review' for r in self):
                raise UserError('Review inputs may only be edited under review.')
        elif set(vals) <= {'manager_id', 'assigned_user_ids'}:
            role(self.env, 'manager')
            if any(r.state != 'draft' for r in self):
                raise UserError('Responsibility may only be changed in draft.')
        else:
            self._draft()
        if 'company_id' in vals and any(r.company_id.id != vals['company_id'] for r in self):
            raise UserError('Contract company cannot be changed. Create another contract.')
        if {'manager_id', 'assigned_user_ids'} & set(vals):
            role(self.env, 'manager')
        result = super().write(vals)
        self._validate()
        if {'manager_id', 'assigned_user_ids'} & set(vals):
            self._audit('assignment', 'Contract responsibility changed')
        return result

    def unlink(self):
        self._draft()
        self.check_access('unlink')
        if self.evidence_ids:
            raise UserError('Contracts with audit history must be preserved; cancel or archive the draft instead.')
        return super().unlink()

    def _audit(self, operation, reason, snapshot=None):
        # Private entry point, called only after authorizing and locking the parent.
        # Audit records have read-only ACLs even for module administrators.
        values = []
        for record in self:
            payload = json.dumps(snapshot or {}, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)
            values.append({'contract_id': record.id, 'operation': operation,
                           'actor_id': self.env.uid, 'occurred_at': fields.Datetime.now(),
                           'reason': reason, 'snapshot': payload,
                           'digest': hashlib.sha256(payload.encode()).hexdigest()})
        evidence = self.env['gt.boq.evidence'].sudo()
        return super(Evidence, evidence).create(values)

    def _transition(self, expected, target, roles, reason):
        role(self.env, *roles)
        self._lock()
        self.check_access('write')
        if any(r.state not in expected for r in self):
            raise UserError('Invalid contract state transition.')
        super(Contract, self).write({'state': target})
        self._audit(target, reason)
        for record in self:
            record.message_post(body='%s: %s' % (target, reason))
        return True

    def action_submit(self):
        role(self.env, 'surveyor')
        self._lock()
        self._validate(complete=True)
        return self._transition({'draft'}, 'under_review', ('surveyor',), 'Submitted for review')

    def action_return(self):
        role(self.env, 'manager')
        self._lock()
        if any(not (r.review_reason or '').strip() for r in self):
            raise ValidationError('A review reason is required.')
        for record in self:
            record._transition({'under_review'}, 'draft', ('manager',), record.review_reason)
        super(Contract, self).write({'review_reason': False, 'approval_reference': False, 'approval_notes': False})
        return True

    def action_cancel(self):
        return self._transition({'draft', 'under_review'}, 'cancelled', ('surveyor', 'manager'), 'Contract cancelled')

    def _snapshot(self, at):
        self.ensure_one()
        identity = lambda r: {'id': r.id, 'name': r.display_name}
        return {
            'version': 1, 'original_data_version': self.mutation_version, 'contract_id': self.id, 'reference': self.reference, 'name': self.name,
            'company': identity(self.company_id), 'customer': identity(self.partner_id),
            'project': identity(self.project_id), 'sale_order': identity(self.sale_order_id) if self.sale_order_id else None,
            'currency': {**identity(self.currency_id), 'rounding': self.currency_id.rounding, 'decimal_places': self.currency_id.decimal_places},
            'contract_date': str(self.contract_date), 'start_date': str(self.start_date),
            'expected_end_date': str(self.expected_end_date), 'description': self.description,
            'total': self.original_amount, 'approval_reference': self.approval_reference,
            'approval_notes': self.approval_notes, 'approver': identity(self.env.user), 'approved_at': str(at),
            'sections': [{'id': s.id, 'code': s.code, 'name': s.name, 'description': s.description,
                          'sequence': s.sequence, 'subtotal': s.subtotal} for s in self.section_ids.sorted(lambda s: (s.sequence, s.id))],
            'items': [{'baseline_item_id': i.id, 'code': i.code, 'name': i.name, 'description': i.description,
                       'section_id': i.section_id.id, 'section_code': i.section_id.code, 'sequence': i.sequence,
                       'product': identity(i.product_id), 'uom': {**identity(i.uom_id), 'factor': i.uom_id.factor,
                       'reference_unit_id': i.uom_id.relative_uom_id.id,
                       'precision_digits': self.env['decimal.precision'].precision_get('Product Unit')},
                       'quantity': i.quantity, 'unit_rate': i.unit_rate, 'amount': i.amount}
                      for i in self.item_ids.sorted(lambda i: (i.sequence, i.id))],
        }

    def action_approve(self):
        role(self.env, 'manager')
        self._lock()
        self.check_access('write')
        if any(r.state != 'under_review' for r in self):
            raise UserError('Only contracts under review can be approved.')
        self._validate(complete=True)
        for record in self:
            if not (record.approval_reference or '').strip() or not (record.approval_notes or '').strip():
                raise ValidationError('Approval reference and approval notes are required.')
        at = fields.Datetime.now()
        for record in self:
            record._audit('approval', record.approval_notes, record._snapshot(at))
        super(Contract, self).write({'state': 'active', 'approved_by_id': self.env.uid, 'approved_at': at})
        for record in self:
            record.message_post(body='Original BOQ approved and activated: %s' % record.approval_reference)
        return True

    def copy(self, default=None):
        self.ensure_one()
        role(self.env, 'surveyor')
        self._lock()
        defaults = dict(default or {})
        reject(defaults, self._technical | {'section_ids', 'item_ids'})
        values = {name: self[name].id if self._fields[name].type == 'many2one' else self[name]
                  for name in ('name', 'company_id', 'partner_id', 'project_id', 'sale_order_id', 'currency_id',
                               'contract_date', 'start_date', 'expected_end_date', 'description')}
        values.update(defaults)
        duplicate = self.create(values)
        sections = {}
        for section in self.section_ids:
            sections[section.id] = self.env['gt.boq.section'].create({
                'contract_id': duplicate.id, 'code': section.code, 'name': section.name,
                'sequence': section.sequence, 'description': section.description}).id
        for item in self.item_ids:
            self.env['gt.boq.item'].create({
                'contract_id': duplicate.id, 'section_id': sections[item.section_id.id],
                'code': item.code, 'name': item.name, 'description': item.description, 'sequence': item.sequence,
                'product_id': item.product_id.id, 'uom_id': item.uom_id.id,
                'quantity': item.quantity, 'unit_rate': item.unit_rate})
        return duplicate

    def action_items(self):
        self.ensure_one()
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'name': 'Original BOQ Items', 'res_model': 'gt.boq.item',
                'view_mode': 'list,form', 'domain': [('contract_id', '=', self.id)],
                'context': {'default_contract_id': self.id}}


class ChildMixin(models.AbstractModel):
    _name = 'gt.boq.child.mixin'
    _description = 'BOQ draft mutation guard'

    contract_id = fields.Many2one('gt.boq.contract', required=True, index=True, ondelete='restrict', check_company=True)
    company_id = fields.Many2one(related='contract_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='contract_id.currency_id', store=True)
    sequence = fields.Integer(default=10)
    code = fields.Char(required=True)
    name = fields.Char(required=True)
    description = fields.Text()

    @api.model_create_multi
    def create(self, vals_list):
        contracts = self.env['gt.boq.contract'].browse(sorted({v.get('contract_id') for v in vals_list if v.get('contract_id')}))
        contracts._draft()
        prepared = []
        seen = set()
        for incoming in vals_list:
            vals = dict(incoming)
            reject(vals, {'company_id', 'currency_id', 'amount', 'subtotal', 'contract_state'})
            reject(self.env.context, {'default_' + f for f in ('company_id', 'currency_id', 'amount', 'subtotal', 'contract_state')})
            self._validate_numeric_input(vals)
            if not vals.get('contract_id'):
                raise ValidationError('A contract is required.')
            vals['code'] = normalize(vals.get('code'))
            key = (vals['contract_id'], vals['code'])
            if key in seen or self.search_count([('contract_id', '=', key[0]), ('code', '=', key[1])]):
                raise ValidationError('BOQ code must be unique within the contract.')
            seen.add(key)
            prepared.append(vals)
        contracts._touch_boq()
        records = super().create(prepared)
        records._validate()
        return records

    def write(self, vals):
        self.check_access('write')
        reject(vals, {'company_id', 'currency_id', 'amount', 'subtotal', 'contract_state'})
        self._validate_numeric_input(vals)
        contracts = self.contract_id
        contracts._draft()
        self.invalidate_recordset()
        if self.contract_id != contracts:
            raise UserError('BOQ parent changed. Retry the operation.')
        if 'contract_id' in vals and any(r.contract_id.id != vals['contract_id'] for r in self):
            raise UserError('Original BOQ records cannot be moved between contracts.')
        vals = dict(vals)
        if 'code' in vals:
            vals['code'] = normalize(vals['code'])
            if len(self) != len(self.contract_id) or self.search_count([
                    ('contract_id', 'in', self.contract_id.ids), ('code', '=', vals['code']), ('id', 'not in', self.ids)]):
                raise ValidationError('BOQ code must be unique within the contract.')
        contracts._touch_boq()
        result = super().write(vals)
        self._validate()
        return result

    def unlink(self):
        self.check_access('unlink')
        contracts = self.contract_id
        contracts._draft()
        self.invalidate_recordset()
        if self.contract_id != contracts:
            raise UserError('BOQ parent changed. Retry the operation.')
        contracts._touch_boq()
        return super().unlink()

    def _validate_numeric_input(self, vals):
        for field in ('quantity', 'unit_rate'):
            if field in vals:
                try:
                    value = float(vals[field])
                except (ValueError, TypeError):
                    raise ValidationError('Quantity and rate must be numbers.') from None
                if not math.isfinite(value) or value < 0 or (field == 'quantity' and value == 0):
                    raise ValidationError('Quantity must be positive and rate nonnegative; both must be finite.')

    def _validate(self):
        for record in self:
            if not normalize(record.code) or not (record.name or '').strip():
                raise ValidationError('A nonblank code and name are required.')
            record._check_company()


class Section(models.Model):
    _name = 'gt.boq.section'
    _inherit = 'gt.boq.child.mixin'
    _description = 'Original BOQ Section'
    _check_company_auto = True
    _order = 'sequence, id'

    item_ids = fields.One2many('gt.boq.item', 'section_id')
    subtotal = fields.Monetary(compute='_compute_subtotal', store=True)
    _code_unique = models.Constraint('UNIQUE(contract_id, code)', 'Section code must be unique within the contract.')

    @api.depends('item_ids.amount')
    def _compute_subtotal(self):
        for section in self:
            section.subtotal = sum(section.item_ids.mapped('amount'))


class Item(models.Model):
    _name = 'gt.boq.item'
    _inherit = 'gt.boq.child.mixin'
    _description = 'Original BOQ Item'
    _check_company_auto = True
    _order = 'sequence, id'

    contract_state = fields.Selection(related='contract_id.state')
    section_id = fields.Many2one('gt.boq.section', required=True, ondelete='restrict', check_company=True,
                                 domain="[('contract_id', '=', contract_id)]")
    product_id = fields.Many2one('product.product', required=True, ondelete='restrict', check_company=True,
                                 domain="[('type', '=', 'service'), ('sale_ok', '=', True), '|', ('company_id', '=', False), ('company_id', '=', company_id)]")
    uom_id = fields.Many2one('uom.uom', required=True, ondelete='restrict')
    quantity = fields.Float(required=True, default=1, digits='Product Unit')
    unit_rate = fields.Monetary(required=True)
    amount = fields.Monetary(compute='_compute_amount', store=True)
    _code_unique = models.Constraint('UNIQUE(contract_id, code)', 'Item code must be unique within the contract.')
    _quantity_positive = models.Constraint("CHECK(quantity > 0 AND quantity < 'Infinity'::float8)", 'Quantity must be positive and finite.')
    _rate_nonnegative = models.Constraint("CHECK(unit_rate >= 0 AND unit_rate < 'Infinity'::float8)", 'Rate must be nonnegative and finite.')

    @api.depends('quantity', 'unit_rate', 'currency_id')
    def _compute_amount(self):
        for item in self:
            value = item.quantity * item.unit_rate
            if not math.isfinite(value):
                raise ValidationError('Line amount must be finite.')
            item.amount = item.currency_id.round(value) if item.currency_id else 0

    @api.onchange('product_id')
    def _onchange_product(self):
        if self.product_id:
            self.uom_id = self.product_id.uom_id
            self.name = self.product_id.display_name

    def _validate(self):
        super()._validate()
        def root(uom):
            seen = set()
            while uom.relative_uom_id:
                if uom.id in seen:
                    raise ValidationError('Cyclic UoM hierarchy.')
                seen.add(uom.id)
                uom = uom.relative_uom_id
            return uom
        for item in self:
            if not item.section_id or item.section_id.contract_id != item.contract_id:
                raise ValidationError('Section must belong to the item contract.')
            if not item.product_id or not item.uom_id:
                raise ValidationError('Service product and UoM are required.')
            product = item.product_id.with_company(item.company_id)
            product.check_access('read')
            if product.type != 'service' or not product.sale_ok:
                raise ValidationError('Select a billable service product.')
            if product.company_id and product.company_id != item.company_id:
                raise ValidationError('Product company must match contract company.')
            if root(item.uom_id) != root(product.uom_id):
                raise ValidationError('UoM must share the product reference unit hierarchy.')
            if not math.isfinite(item.quantity) or item.uom_id.compare(item.quantity, 0) <= 0:
                raise ValidationError('Quantity must be strictly positive at Product Unit precision.')
            if not math.isfinite(item.unit_rate) or item.unit_rate < 0:
                raise ValidationError('Unit rate must be nonnegative and finite.')


class Evidence(models.Model):
    _name = 'gt.boq.evidence'
    _description = 'Immutable BOQ Audit Evidence'
    _order = 'id desc'
    _check_company_auto = True

    contract_id = fields.Many2one('gt.boq.contract', required=True, ondelete='restrict', index=True, check_company=True)
    company_id = fields.Many2one(related='contract_id.company_id', store=True, index=True)
    operation = fields.Char(required=True)
    actor_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    occurred_at = fields.Datetime(required=True)
    reason = fields.Text(required=True)
    snapshot = fields.Text(required=True)
    digest = fields.Char(required=True)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError('Audit evidence is generated only by authorized business operations.')

    def write(self, vals):
        raise AccessError('Audit evidence is immutable.')

    def unlink(self):
        raise AccessError('Audit evidence is immutable.')

    def copy(self, default=None):
        raise AccessError('Audit evidence cannot be copied.')
