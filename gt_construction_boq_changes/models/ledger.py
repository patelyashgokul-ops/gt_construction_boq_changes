# Copyright 2026 Golok Technology. License OPL-1.
"""Immutable commercial history. Only private, contract-locked services append rows."""
import hashlib
import json
import logging
import math

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .boq import Contract, role
from .measurement import MeasurementLine, canonical
from .measurement_summary import ContractMeasurementSummary


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def amount(currency, components):
    value = math.fsum(q * rate for q, rate in components)
    if not math.isfinite(value):
        raise ValidationError('The commercial amount must be finite.')
    return currency.round(value)


class Frozen(models.AbstractModel):
    _name = 'gt.boq.frozen'
    _description = 'Immutable BOQ history'

    contract_id = fields.Many2one('gt.boq.contract', required=True, index=True, ondelete='restrict')
    company_id = fields.Many2one(related='contract_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='contract_id.currency_id', store=True)

    def _insert(self, values):
        return super(Frozen, self.sudo().with_context({})).create(values)

    @api.model_create_multi
    def create(self, vals_list):
        raise AccessError('Only the commercial workflow may create history.')

    def write(self, vals):
        raise AccessError('Commercial history is immutable.')

    def unlink(self):
        raise AccessError('Commercial history is immutable.')

    def copy(self, default=None):
        raise AccessError('Commercial history cannot be copied.')


class WorkItem(models.Model):
    _name = 'gt.boq.work.item'
    _inherit = 'gt.boq.frozen'
    _description = 'Authorized BOQ work item'
    _order = 'code, id'
    _rec_names_search = ['code', 'name']

    code = fields.Char(required=True)
    name = fields.Char(required=True)
    description = fields.Text()
    section_code = fields.Char(required=True)
    section_name = fields.Char(required=True)
    section_id = fields.Many2one('gt.boq.section', ondelete='restrict')
    original_boq_item_id = fields.Many2one('gt.boq.item', ondelete='restrict', index=True)
    revision_id = fields.Many2one('gt.boq.revision', required=True, ondelete='restrict')
    variation_id = fields.Many2one(related='revision_id.source_variation_id')
    product_id = fields.Many2one('product.product', required=True, ondelete='restrict')
    uom_id = fields.Many2one('uom.uom', required=True, ondelete='restrict')
    identity_snapshot = fields.Text(required=True)
    quantity = fields.Float(required=True, digits='Product Unit', string='Original quantity')
    tranche_ids = fields.One2many('gt.boq.rate.tranche', 'work_item_id')
    event_ids = fields.One2many('gt.boq.allocation.event', 'work_item_id')
    authorized_quantity = fields.Float(compute='_balance', digits='Product Unit')
    authorized_amount = fields.Monetary(compute='_balance')
    measured_quantity = fields.Float(compute='_balance', digits='Product Unit')
    allocated_quantity = fields.Float(compute='_balance', digits='Product Unit')
    excess_quantity = fields.Float(compute='_balance', digits='Product Unit', search='_search_excess')
    remaining_quantity = fields.Float(compute='_balance', digits='Product Unit')
    pending_quantity = fields.Float(compute='_pending', digits='Product Unit')
    projected_excess_quantity = fields.Float(compute='_pending', digits='Product Unit')
    omitted = fields.Boolean(compute='_balance', search='_search_omitted')
    rate_schedule = fields.Char(compute='_balance')
    _origin_unique = models.Constraint('UNIQUE(original_boq_item_id)', 'Original BOQ identity already registered.')
    _code_unique = models.Constraint('UNIQUE(contract_id,code)', 'This work code is already reserved.')

    @api.depends('code', 'name')
    def _compute_display_name(self):
        for item in self:
            item.display_name = f'[{item.code}] {item.name}'

    @api.depends_context('uid')
    @api.depends('measured_quantity', 'authorized_quantity')
    def _pending(self):
        totals = self.env['gt.boq.quantity.service']._totals(self, pending=True)
        for item in self:
            item.pending_quantity = item.uom_id.round(totals[item.id])
            item.projected_excess_quantity = max(item.uom_id.round(
                item.measured_quantity + item.pending_quantity - item.authorized_quantity), 0)

    def _search_excess(self, operator, value):
        if operator != '>' or value != 0:
            return NotImplemented
        return [('id', 'in', self.search([]).filtered('excess_quantity').ids)]

    def _search_omitted(self, operator, value):
        if operator not in ('in', 'not in'):
            return NotImplemented
        return [('id', operator, self.search([]).filtered('omitted').ids)]

    @api.depends('tranche_ids.balance', 'tranche_ids.allocated', 'event_ids.excess')
    def _balance(self):
        grouped = self.env['gt.boq.allocation.event']._read_group(
            [('work_item_id', 'in', self.ids)], ['work_item_id'], ['excess:sum'])
        excess = {i.id: qty for i, qty in grouped}
        self.tranche_ids.mapped('balance')
        for i in self:
            ts = i.tranche_ids.filtered('balance')
            rounded = i.uom_id.round
            i.authorized_quantity = rounded(sum(ts.mapped('balance')))
            i.authorized_amount = amount(i.currency_id, [(t.balance, t.rate) for t in ts])
            i.allocated_quantity = rounded(sum(ts.mapped('allocated')))
            i.remaining_quantity = rounded(i.authorized_quantity - i.allocated_quantity)
            i.excess_quantity = rounded(excess.get(i.id, 0))
            i.measured_quantity = rounded(i.allocated_quantity + i.excess_quantity)
            i.omitted = not i.authorized_quantity
            i.rate_schedule = ', '.join(f'{t.balance} × {t.rate}' for t in ts)

    def _resolve_input(self, values):
        originals = self.search([('original_boq_item_id', 'in', [v['boq_item_id'] for v in values if v.get('boq_item_id')])])
        mapping = {w.original_boq_item_id.id: w.id for w in originals}
        selected = self.browse([v['work_item_id'] for v in values if v.get('work_item_id')])
        selected.check_access('read')
        reverse = {w.id: w.original_boq_item_id.id for w in originals | selected}
        for v in values:
            key = v.get('work_item_id') or mapping.get(v.get('boq_item_id'))
            if not key or (v.get('boq_item_id') and v['boq_item_id'] != reverse[key]):
                raise ValidationError('Select a matching authorized work item.')
            v.update(work_item_id=key, boq_item_id=reverse[key])

    def action_variation(self):
        self.ensure_one()
        self.check_access('read')
        role(self.env, 'surveyor')
        if self.excess_quantity <= 0:
            raise ValidationError('Select an item with live excess.')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.boq.variation', 'view_mode': 'form',
                'context': {'default_contract_id': self.contract_id.id, 'default_name': 'Authorize excess ' + self.code,
                            'default_line_ids': [(0, 0, {'change_type': 'increase', 'work_item_id': self.id})]}}

    def _reconcile(self):
        totals = self.env['gt.boq.quantity.service']._totals(self)
        for item in self:
            if item.uom_id.compare(item.measured_quantity, totals[item.id]) or item.excess_quantity < 0 or (
                    item.excess_quantity and item.remaining_quantity):
                raise ValidationError('Unreconciled measured balance for ' + item.code)

    def _reconcile_sources(self):
        """Check each standard source independently, including fully reversed work."""
        lines = self.env['gt.boq.measurement.line']
        domain = [('work_item_id', 'in', self.ids), ('measurement_state', '=', 'approved')]
        standards = lines.search(domain + [('measurement_type', '=', 'standard')])
        corrected = {source.id: q for source, q in lines._read_group(
            domain + [('measurement_type', '=', 'correction')], ['correction_source_line_id'],
            ['approved_quantity_snapshot:sum'])}
        movements = self.env['gt.boq.allocation.event']._read_group(
            [('work_item_id', 'in', self.ids), ('source_id', '!=', False)], ['source_id', 'work_item_id'],
            ['allocated:sum', 'excess:sum'])
        if len(movements) != len(standards) or {s.id for s, *_ in movements} != set(standards.ids):
            raise ValidationError('Missing or inconsistent measurement allocation sources.')
        for source, item, allocated, excess in movements:
            unit = item.uom_id
            actual = source.approved_quantity_snapshot - corrected.get(source.id, 0)
            if (source.work_item_id != item or unit.compare(allocated, 0) < 0 or unit.compare(excess, 0) < 0
                    or unit.compare(actual, allocated + excess)):
                raise ValidationError('Measurement source does not reconcile for ' + item.code)


class Revision(models.Model):
    _name = 'gt.boq.revision'
    _inherit = 'gt.boq.frozen'
    _description = 'Approved BOQ revision'
    _order = 'contract_id, revision_number desc'

    name = fields.Char(required=True)
    revision_number = fields.Integer(required=True)
    previous_revision_id = fields.Many2one('gt.boq.revision', ondelete='restrict')
    source_variation_id = fields.Many2one('gt.boq.variation', ondelete='restrict')
    approved_at = fields.Datetime(required=True)
    internal_approved_by_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    client_approved_by_id = fields.Many2one('res.users', ondelete='restrict')
    original_contract_amount = fields.Monetary()
    previous_contract_amount = fields.Monetary()
    approved_variation_amount = fields.Monetary()
    revised_contract_amount = fields.Monetary()
    line_ids = fields.One2many('gt.boq.revision.line', 'revision_id')
    snapshot_version = fields.Integer(default=1)
    snapshot_digest = fields.Char()
    _number = models.Constraint('UNIQUE(contract_id,revision_number)', 'Duplicate revision.')
    _source = models.Constraint('UNIQUE(source_variation_id)', 'Already revised.')
    _previous = models.Constraint('UNIQUE(previous_revision_id)', 'Conflicting revision.')

    def action_compare(self):
        self.ensure_one()
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'res_model': 'gt.boq.compare', 'target': 'new',
                'view_mode': 'form', 'context': {'default_contract_id': self.contract_id.id,
                'default_before_id': self.previous_revision_id.id, 'default_after_id': self.id}}

    def _seal(self):
        c = self.contract_id
        items = c.work_item_ids.sorted('id')
        rows = [dict(contract_id=c.id, revision_id=self.id, work_item_id=i.id,
                     identity_snapshot=i.identity_snapshot, authorized_quantity=i.authorized_quantity,
                     authorized_amount=i.authorized_amount, omitted=i.omitted,
                     rate_schedule_snapshot=canonical([[t.id, t.balance, t.rate] for t in i.tranche_ids if t.balance]))
                for i in items]
        currency = c.currency_id
        previous_changes = sum(c.revision_ids.mapped('approved_variation_amount'))
        if currency.compare_amounts(sum(i.authorized_amount for i in items), self.revised_contract_amount) or (
                currency.compare_amounts(c.original_amount + previous_changes, self.revised_contract_amount)):
            raise ValidationError('Revision does not reconcile with the original and approved changes.')
        self.env['gt.boq.revision.line']._insert(rows)
        super(Frozen, self).write({'snapshot_digest': digest(canonical(rows))})
        super(Contract, c).write({'current_revision_id': self.id, 'commercial_issue': False})
        self.env['gt.boq.quantity.service']._invalidate()


class RevisionLine(models.Model):
    _name = 'gt.boq.revision.line'
    _inherit = 'gt.boq.frozen'
    _description = 'Approved BOQ line'
    _rec_name = 'work_item_id'

    revision_id = fields.Many2one('gt.boq.revision', required=True, index=True, ondelete='restrict')
    work_item_id = fields.Many2one('gt.boq.work.item', required=True, index=True, ondelete='restrict')
    identity_snapshot = fields.Text(required=True)
    authorized_quantity = fields.Float(digits='Product Unit')
    authorized_amount = fields.Monetary()
    rate_schedule_snapshot = fields.Text(required=True)
    omitted = fields.Boolean()
    _item = models.Constraint('UNIQUE(revision_id,work_item_id)', 'Duplicate revised item.')


class Tranche(models.Model):
    _name = 'gt.boq.rate.tranche'
    _inherit = 'gt.boq.frozen'
    _description = 'Authorized rate tranche'
    _order = 'id'

    work_item_id = fields.Many2one('gt.boq.work.item', required=True, index=True, ondelete='restrict')
    revision_id = fields.Many2one('gt.boq.revision', required=True, ondelete='restrict')
    variation_id = fields.Many2one(related='revision_id.source_variation_id')
    quantity = fields.Float(required=True, digits='Product Unit')
    rate = fields.Float(required=True, digits=(24, 8))
    event_ids = fields.One2many('gt.boq.allocation.event', 'tranche_id')
    balance = fields.Float(compute='_balances', digits='Product Unit')
    allocated = fields.Float(compute='_balances', digits='Product Unit')
    available = fields.Float(compute='_balances', digits='Product Unit')
    _per_revision = models.Constraint('UNIQUE(work_item_id,revision_id)', 'Duplicate rate authorization.')

    @api.depends('event_ids.authorization', 'event_ids.allocated')
    def _balances(self):
        grouped = self.env['gt.boq.allocation.event']._read_group(
            [('tranche_id', 'in', self.ids)], ['tranche_id'], ['authorization:sum', 'allocated:sum'])
        values = {t.id: (a, b) for t, a, b in grouped}
        for t in self:
            rounded = t.work_item_id.uom_id.round
            a, b = values.get(t.id, (0, 0))
            t.balance, t.allocated, t.available = rounded(a), rounded(b), rounded(a - b)
            if t.available < 0 or t.allocated < 0:
                raise ValidationError('Invalid commercial capacity.')

    @api.depends('work_item_id', 'rate', 'available')
    def _compute_display_name(self):
        for t in self:
            t.display_name = f'{t.work_item_id.code} / #{t.id} / {t.available} available at {t.rate}'


class Allocation(models.Model):
    _name = 'gt.boq.allocation.event'
    _inherit = 'gt.boq.frozen'
    _description = 'Commercial quantity movement'
    _order = 'id'
    _rec_name = 'event_key'

    event_key = fields.Char(required=True)
    kind = fields.Selection([(s, s.title()) for s in ('authorize', 'reduce', 'replace', 'allocate',
                             'excess', 'reverse', 'reallocate')], required=True)
    revision_id = fields.Many2one('gt.boq.revision', required=True, index=True, ondelete='restrict')
    work_item_id = fields.Many2one('gt.boq.work.item', required=True, index=True, ondelete='restrict')
    tranche_id = fields.Many2one('gt.boq.rate.tranche', index=True, ondelete='restrict')
    rate = fields.Float(related='tranche_id.rate')
    origin_revision_id = fields.Many2one(related='tranche_id.revision_id', string='Rate origin')
    origin_variation_id = fields.Many2one(related='tranche_id.variation_id')
    source_id = fields.Many2one('gt.boq.measurement.line', index=True, ondelete='restrict')
    correction_id = fields.Many2one('gt.boq.measurement.line', index=True, ondelete='restrict')
    reversed_id = fields.Many2one('gt.boq.allocation.event', index=True, ondelete='restrict')
    reversal_ids = fields.One2many('gt.boq.allocation.event', 'reversed_id')
    authorization = fields.Float(digits='Product Unit')
    allocated = fields.Float(digits='Product Unit')
    excess = fields.Float(digits='Product Unit')
    net_allocated = fields.Float(compute='_net', digits='Product Unit')
    _key_unique = models.Constraint('UNIQUE(event_key)', 'Commercial event already recorded.')

    @api.depends('reversal_ids.allocated', 'allocated')
    def _net(self):
        for e in self:
            e.net_allocated = e.work_item_id.uom_id.round(
                e.allocated + sum(e.reversal_ids.mapped('allocated'))) if e.allocated > 0 else 0

    def _append(self, revision, prefix, rows):
        values = []
        for row in rows:
            key = [prefix, row['kind'], row['work_item_id'], row.get('source_id'), row.get('tranche_id'),
                   row.get('reversed_id')]
            values.append(dict(row, contract_id=revision.contract_id.id, revision_id=revision.id,
                               event_key=canonical(key)))
        return self._insert(values) if values else self

    def _refill(self, items, revision, prefix):
        """Spend oldest excess first, independently for each work item."""
        rows = []
        sources = self._read_group([('work_item_id', 'in', items.ids), ('source_id', '!=', False)],
                                   ['source_id'], ['excess:sum'])
        remaining = {t.id: t.available for t in items.tranche_ids}
        for source, excess in sorted(sources, key=lambda pair: (pair[0].approval_sequence, pair[0].id)):
            i = source.work_item_id
            excess = i.uom_id.round(excess)
            if excess <= 0:
                continue
            for t in i.tranche_ids:
                q = min(remaining[t.id], excess)
                if q:
                    rows.append(dict(kind='reallocate', work_item_id=i.id, source_id=source.id,
                                     tranche_id=t.id, allocated=q, excess=-q))
                    remaining[t.id] = i.uom_id.round(remaining[t.id] - q)
                    excess = i.uom_id.round(excess - q)
                if not excess:
                    break
        return self._append(revision, prefix, rows)

    def _measure(self, sheet, replay=False):
        revision = sheet.contract_id.current_revision_id
        if not revision or sheet.contract_id.commercial_issue:
            raise ValidationError('Reconcile the original authorization before measuring.')
        prefix = f'M{sheet.id}'
        rows = []
        items = sheet.line_ids.work_item_id
        items.tranche_ids.mapped('available')
        for line in sheet.line_ids:
            i = line.work_item_id
            rounded = i.uom_id.round
            remaining = line.approved_quantity_snapshot
            source = line.correction_source_line_id
            if source:
                history = source.allocation_ids
                excess = rounded(sum(history.mapped('excess')))
                q = min(remaining, excess)
                base = dict(kind='reverse', work_item_id=i.id, source_id=source.id, correction_id=line.id)
                if q:
                    rows.append(dict(base, excess=-q, reversed_id=history.filtered(lambda x: x.kind == 'excess').id))
                    remaining = rounded(remaining - q)
                for event in history.sorted('id', reverse=True):
                    if not remaining:
                        break
                    q = min(remaining, event.net_allocated)
                    if q:
                        rows.append(dict(base, allocated=-q, tranche_id=event.tranche_id.id, reversed_id=event.id))
                        remaining = rounded(remaining - q)
                if remaining:
                    raise ValidationError('Missing source allocation for correction.')
            else:
                for t in i.tranche_ids:
                    q = min(remaining, t.available)
                    if q:
                        rows.append(dict(kind='allocate', work_item_id=i.id, source_id=line.id,
                                         tranche_id=t.id, allocated=q))
                        remaining = rounded(remaining - q)
                    if not remaining:
                        break
                if remaining:
                    rows.append(dict(kind='excess', work_item_id=i.id, source_id=line.id, excess=remaining))
        self._append(revision, prefix, rows)
        if sheet.measurement_type == 'correction':
            self._refill(items, revision, prefix)
        if not replay:
            items._reconcile()
            sheet.contract_id._stale(items)


class CommercialContract(models.Model):
    _inherit = 'gt.boq.contract'

    current_revision_id = fields.Many2one('gt.boq.revision', readonly=True, copy=False, ondelete='restrict')
    commercial_issue = fields.Text(readonly=True, copy=False)
    work_item_ids = fields.One2many('gt.boq.work.item', 'contract_id', readonly=True)
    revision_ids = fields.One2many('gt.boq.revision', 'contract_id', readonly=True)
    tranche_ids = fields.One2many('gt.boq.rate.tranche', 'contract_id', readonly=True)
    variation_ids = fields.One2many('gt.boq.variation', 'contract_id', readonly=True)
    client_ids = fields.One2many('gt.boq.client', 'contract_id', readonly=True, groups='gt_construction_boq_changes.group_manager')
    _technical = ContractMeasurementSummary._technical | {'current_revision_id', 'commercial_issue', 'work_item_ids',
        'revision_ids', 'variation_ids', 'client_ids', 'tranche_ids'}

    def action_approve(self):
        result = super().action_approve()
        for c in self.sudo().with_context({}):
            c._baseline()
        return result

    def _new_revision(self, variation=None):
        self.ensure_one()
        prev = self.current_revision_id
        number = prev.revision_number + 1 if prev else 0
        return self.env['gt.boq.revision']._insert(dict(
            name=f'{self.reference} / R{number}', contract_id=self.id, revision_number=number,
            previous_revision_id=prev.id, source_variation_id=variation.id if variation else False,
            approved_at=fields.Datetime.now() if variation else self.approved_at,
            internal_approved_by_id=variation.internal_approved_by_id.id if variation else self.approved_by_id.id,
            client_approved_by_id=self.env.uid if variation else False,
            original_contract_amount=self.original_amount,
            previous_contract_amount=prev.revised_contract_amount if prev else self.original_amount,
            approved_variation_amount=variation.net_variation_amount if variation else 0,
            revised_contract_amount=variation.proposed_contract_amount if variation else self.original_amount))

    def _baseline(self):
        if self.current_revision_id:
            self.work_item_ids._reconcile()
            self.work_item_ids._reconcile_sources()
            return
        evidence = self.evidence_ids.filtered(lambda e: e.operation == 'approval')
        if len(evidence) != 1 or digest(evidence.snapshot) != evidence.digest:
            raise ValidationError('Missing or invalid original evidence.')
        data = json.loads(evidence.snapshot)
        sections = {s['id']: s['name'] for s in data['sections']}
        if data['contract_id'] != self.id or {i['baseline_item_id'] for i in data['items']} != set(self.item_ids.ids):
            raise ValidationError('Original identity mismatch.')
        revision = self._new_revision()
        items = self.env['gt.boq.work.item']._insert([dict(
            contract_id=self.id, revision_id=revision.id, original_boq_item_id=i['baseline_item_id'],
            section_id=i['section_id'], section_code=i['section_code'], section_name=sections[i['section_id']],
            product_id=i['product']['id'], uom_id=i['uom']['id'], name=i['name'], code=i['code'],
            description=i['description'], quantity=i['quantity'], identity_snapshot=canonical(i)) for i in data['items']])
        rates = self.env['gt.boq.rate.tranche']._insert([dict(contract_id=self.id, revision_id=revision.id,
            work_item_id=w.id, quantity=w.quantity, rate=i['unit_rate']) for w, i in zip(items, data['items'])])
        ledger = self.env['gt.boq.allocation.event']
        ledger._append(revision, f'R{revision.id}', [dict(kind='authorize', work_item_id=t.work_item_id.id,
                       tranche_id=t.id, authorization=t.quantity) for t in rates])
        revision._seal()
        mapping = {i.original_boq_item_id.id: i.id for i in items}
        sheets = self.env['gt.boq.measurement'].with_context(active_test=False).search(
            [('contract_id', '=', self.id)], order='approval_sequence,id')
        for line in sheets.line_ids:
            super(MeasurementLine, line).write({'work_item_id': mapping[line.boq_item_id.id]})
        for seq, m in enumerate(sheets.filtered(lambda s: s.state == 'approved'), 1):
            snapshot = json.loads(m.approval_snapshot)
            entries = {x['line_id']: x for x in snapshot['lines']}
            if not m.line_ids or seq != m.approval_sequence or seq != snapshot['approval_sequence'] or (
                    snapshot['measurement_id'] != m.id or snapshot['type'] != m.measurement_type or
                    set(entries) != set(m.line_ids.ids)):
                raise ValidationError('Inconsistent approval sequence or measurement snapshot.')
            for line in m.line_ids:
                entry = entries[line.id]
                source = line.correction_source_line_id
                if (bool(source) != (m.measurement_type == 'correction') or
                        (source and (source.measurement_type != 'standard' or source.work_item_id != line.work_item_id
                                     or source.approval_sequence >= seq)) or
                        entry['item_id'] != line.boq_item_id.id or line.approval_sequence != seq or
                        entry['current'] != line.approved_quantity_snapshot or line.current_quantity != entry['current']
                        or entry['correction_source_line_id'] != line.correction_source_line_id.id):
                    raise ValidationError('Original measurement evidence mismatch.')
            ledger._measure(m, replay=True)
        items._reconcile()
        items._reconcile_sources()

    @api.model
    def _migrate_commercial(self):
        for c in self.sudo().with_context(active_test=False).search([('state', '=', 'active')], order='id'):
            c.lock_for_update()
            try:
                with self.env.cr.savepoint():
                    c._baseline()
            except (ValidationError, KeyError, TypeError, ValueError) as exc:
                logging.getLogger(__name__).error('Commercial migration blocked on contract %s: %s', c.id, exc)
                super(Contract, c).write({'commercial_issue': str(exc) or 'Invalid approval history'})
