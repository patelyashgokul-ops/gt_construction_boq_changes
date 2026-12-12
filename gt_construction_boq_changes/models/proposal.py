# Copyright 2026 Golok Technology. License OPL-1.
import json
import math

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError

from .boq import normalize, reject
from .ledger import amount
from .measurement import canonical


def inputs(model, values, allowed):
    reject(values, set(model._fields) - allowed)
    reject(model.env.context, {'default_' + f for f in set(model._fields) - allowed})


def numeric(value, precision):
    try:
        n = float(value)
    except (ValueError, TypeError, OverflowError):
        raise ValidationError('Enter a numeric quantity or rate.') from None
    if not math.isfinite(n) or n < 0 or n >= 1e15 or round(n, precision) != n:
        raise ValidationError('Enter a finite nonnegative value within the supported precision.')


class DraftPart(models.AbstractModel):
    _name = 'gt.boq.draft.part'
    _description = 'Variation draft protection'

    @api.model_create_multi
    def create(self, vals_list):
        prepared = []
        for v in vals_list:
            inputs(self, v, self._inputs)
            vals = {**self.default_get(list(self._inputs)), **v}
            self._numbers(vals)
            if not vals.get(self._parent_field):
                raise ValidationError('Select the proposal first.')
            prepared.append(vals)
        parents = self.env[self._fields[self._parent_field].comodel_name].browse(
            sorted({v[self._parent_field] for v in prepared}))
        parents._draft()
        records = super().create(prepared)
        records._check_links()
        return records

    def _numbers(self, vals):
        for key in ('quantity', 'proposed_quantity', 'proposed_unit_rate'):
            if key in vals:
                numeric(vals[key], 8 if key == 'proposed_unit_rate' else
                        self.env['decimal.precision'].precision_get('Product Unit'))

    def write(self, vals):
        inputs(self, vals, self._inputs - {self._parent_field})
        self.check_access('write')
        self[self._parent_field]._draft()
        self._numbers(vals)
        result = super().write(vals)
        self._check_links()
        return result

    def unlink(self):
        self.check_access('unlink')
        self[self._parent_field]._draft()
        return super().unlink()

    def copy(self, default=None):
        raise AccessError('Recreate the rejected proposal as a whole.')


class Selection(models.Model):
    _name = 'gt.boq.selection'
    _inherit = 'gt.boq.draft.part'
    _description = 'Selected unused rate capacity'
    _parent_field = 'line_id'
    _inputs = {'line_id', 'tranche_id', 'quantity'}

    line_id = fields.Many2one('gt.boq.variation.line', required=True, ondelete='cascade', index=True)
    contract_id = fields.Many2one(related='line_id.contract_id', store=True, index=True)
    company_id = fields.Many2one(related='contract_id.company_id', store=True)
    tranche_id = fields.Many2one('gt.boq.rate.tranche', required=True, ondelete='restrict')
    quantity = fields.Float(required=True, digits='Product Unit')
    rate = fields.Float(related='tranche_id.rate')
    available = fields.Float(related='tranche_id.available')
    _once = models.Constraint('UNIQUE(line_id,tranche_id)', 'Select each tranche once.')

    def _check_links(self):
        for s in self:
            s.tranche_id.check_access('read')
            if s.tranche_id.work_item_id != s.line_id.work_item_id or s.quantity <= 0:
                raise ValidationError('Choose positive capacity from the same work item.')


class VariationLine(models.Model):
    _name = 'gt.boq.variation.line'
    _inherit = 'gt.boq.draft.part'
    _description = 'Proposed commercial instruction'
    _order = 'sequence, id'
    _parent_field = 'variation_id'
    _inputs = {'variation_id', 'sequence', 'change_type', 'work_item_id', 'proposed_quantity',
               'proposed_unit_rate', 'justification', 'evidence_reference', 'proposed_item_code',
               'proposed_item_name', 'proposed_description', 'section_code', 'section_name',
               'product_id', 'uom_id', 'selection_ids'}

    variation_id = fields.Many2one('gt.boq.variation', required=True, ondelete='cascade', index=True)
    contract_id = fields.Many2one(related='variation_id.contract_id', store=True, index=True)
    company_id = fields.Many2one(related='contract_id.company_id', store=True)
    currency_id = fields.Many2one(related='contract_id.currency_id')
    sequence = fields.Integer(default=10)
    change_type = fields.Selection([('increase', 'Quantity Increase'), ('decrease', 'Quantity Decrease'),
        ('new', 'New BOQ Item'), ('omit', 'Work Omission'), ('rate', 'Prospective Rate Change')], required=True)
    work_item_id = fields.Many2one('gt.boq.work.item', ondelete='restrict', index=True,
                                  domain="[('contract_id','=',contract_id)]")
    proposed_quantity = fields.Float(digits='Product Unit', string='Quantity affected')
    proposed_unit_rate = fields.Float(digits=(24, 8), default=-1, string='Agreed rate')
    justification = fields.Text(required=True)
    evidence_reference = fields.Char()
    proposed_item_code = fields.Char()
    proposed_item_name = fields.Char()
    proposed_description = fields.Text()
    section_code = fields.Char()
    section_name = fields.Char()
    product_id = fields.Many2one('product.product', ondelete='restrict',
                                 domain="[('type','=','service'),('sale_ok','=',True),'|',('company_id','=',False),('company_id','=',company_id)]")
    uom_id = fields.Many2one('uom.uom', ondelete='restrict')
    selection_ids = fields.One2many('gt.boq.selection', 'line_id')
    current_authorized_quantity = fields.Float(compute='_impact', digits='Product Unit')
    current_measured_quantity = fields.Float(compute='_impact', digits='Product Unit')
    current_excess_quantity = fields.Float(compute='_impact', digits='Product Unit')
    current_unmeasured_quantity = fields.Float(compute='_impact', digits='Product Unit')
    revised_quantity = fields.Float(compute='_impact', digits='Product Unit')
    current_item_amount = fields.Monetary(compute='_impact')
    proposed_item_amount = fields.Monetary(compute='_impact')
    financial_impact = fields.Monetary(compute='_impact')
    schedule = fields.Char(compute='_impact')
    _unique_instruction = models.Constraint('UNIQUE(variation_id,work_item_id)', 'One instruction per work item.')

    def _draft(self):
        self.check_access('read')
        self.variation_id._draft()

    @api.onchange('product_id')
    def _onchange_product(self):
        if self.product_id:
            self.uom_id = self.product_id.uom_id

    @api.onchange('change_type')
    def _onchange_type(self):
        self.proposed_unit_rate = 0 if self.change_type in ('decrease', 'omit') else -1
        self.selection_ids = False
        if self.change_type == 'new':
            self.work_item_id = False

    @api.model_create_multi
    def create(self, vals_list):
        prepared = []
        for v in vals_list:
            v = dict(v)
            if v.get('change_type') in ('omit', 'decrease'):
                v.setdefault('proposed_unit_rate', 0)
            if 'proposed_unit_rate' not in v:
                raise ValidationError('Enter an explicit agreed rate.')
            prepared.append(v)
        return super().create(prepared)

    def _check_links(self):
        self.work_item_id.check_access('read')
        self.selection_ids._check_links()
        for l in self:
            i = l.work_item_id
            if bool(i) != (l.change_type != 'new') or (i and i.contract_id != l.contract_id):
                raise ValidationError('Choose an authorized item on this contract for existing work only.')
            if l.change_type not in ('rate', 'decrease') and l.selection_ids:
                raise ValidationError('Only reductions and repricing use selected tranches.')
            if l.change_type in ('decrease', 'omit') and l.proposed_unit_rate:
                raise ValidationError('Deductions use the authorized rates.')
            if i and any((l.product_id, l.uom_id, l.section_code, l.section_name, l.proposed_item_code,
                          l.proposed_description, l.proposed_item_name)):
                raise ValidationError('Existing work identity cannot be changed.')
            if l.change_type == 'new':
                l._identity()

    def _identity(self):
        if self.work_item_id:
            return json.loads(self.work_item_id.identity_snapshot)
        product, unit = self.product_id, self.uom_id
        product.check_access('read')
        unit.check_access('read')
        if not all((x or '').strip() for x in (self.proposed_item_code, self.proposed_item_name,
                self.proposed_description, self.section_code, self.section_name)):
            raise ValidationError('Provide item code, name, description and commercial section code and name.')
        if not product or not product.active or not product.sale_ok or product.type != 'service' or (
                product.company_id and product.company_id != self.company_id):
            raise ValidationError('Choose an active billable service for this company.')

        def root(u):
            while u.relative_uom_id:
                u = u.relative_uom_id
            return u

        if not unit or root(unit) != root(product.uom_id):
            raise ValidationError('Select a product-compatible unit.')
        return dict(code=normalize(self.proposed_item_code), name=self.proposed_item_name,
            description=self.proposed_description, section_code=normalize(self.section_code),
            section_name=self.section_name, quantity=self.proposed_quantity, unit_rate=self.proposed_unit_rate,
            product=dict(id=product.id, name=product.with_context(lang=False).name),
            uom=dict(id=unit.id, name=unit.with_context(lang=False).name, factor=unit.factor))

    def _quote(self, strict=True):
        i, kind, q, rate = self.work_item_id, self.change_type, self.proposed_quantity, self.proposed_unit_rate
        ts = i.tranche_ids.filtered('balance')
        cuts = {s.tranche_id.id: s.quantity for s in self.selection_ids}
        if kind == 'omit':
            cuts = {t.id: t.balance for t in ts}
        if strict:
            if not (self.justification or '').strip():
                raise ValidationError('Explain each proposed instruction.')
            if kind in ('increase', 'new') and not ((self.evidence_reference or '').strip() or
                    self.variation_id.internal_ids or self.variation_id.shared_ids):
                raise ValidationError('Supply supporting evidence or an external reference.')
            if i and i.omitted and kind != 'increase':
                raise ValidationError('Restore omitted work by quantity increase.')
            if kind != 'omit' and (q <= 0 or rate < 0):
                raise ValidationError('Enter positive quantity and a nonnegative agreed rate.')
            if kind == 'omit':
                if q or i.measured_quantity or i.allocated_quantity or self.env['gt.boq.measurement.line'].search_count([
                        ('work_item_id', '=', i.id), ('measurement_state', 'in', ['submitted', 'verified'])]):
                    raise ValidationError('Omission requires no measured or pending work and no partial quantity.')
            if kind in ('rate', 'decrease'):
                if i.uom_id.compare(sum(cuts.values()), q) or set(cuts) - set(ts.ids) or any(
                        i.uom_id.compare(cuts.get(t.id, 0), t.available) > 0 for t in ts):
                    raise ValidationError('Select the exact unused tranche quantities.')
                if kind == 'decrease' and i.uom_id.compare(q, i.authorized_quantity) >= 0:
                    raise ValidationError('Use work omission to remove all capacity.')
                if kind == 'rate' and any(t.rate == rate for t in ts if t.id in cuts):
                    raise ValidationError('Choose a different prospective rate.')
        parts = [(i.uom_id.round(t.balance - cuts.get(t.id, 0)), t.rate) for t in ts]
        if kind in ('rate', 'increase', 'new'):
            parts.append((q, rate))
        old = i.authorized_amount or 0.0
        new = amount(self.currency_id, parts) if self.currency_id else 0
        return dict(current_authorized_quantity=i.authorized_quantity or 0, current_measured_quantity=i.measured_quantity or 0,
                    current_excess_quantity=i.excess_quantity or 0, current_unmeasured_quantity=i.remaining_quantity or 0,
                    revised_quantity=sum(x for x, r in parts), current_item_amount=old, proposed_item_amount=new,
                    financial_impact=self.currency_id.round(new - old) if self.currency_id else 0,
                    schedule=i.rate_schedule or '', cuts=sorted(cuts.items()),
                    components=[[t.id, t.balance, t.rate, t.allocated] for t in ts],
                    proposed_schedule=', '.join(f'{x} × {r}' for x, r in parts if x),
                    excess_authorized=min(i.excess_quantity, q) if kind == 'increase' else 0)

    @api.depends('work_item_id.authorized_quantity', 'work_item_id.measured_quantity', 'proposed_quantity',
                 'proposed_unit_rate', 'change_type', 'selection_ids.quantity', 'selection_ids.tranche_id',
                 'variation_id.proposal_snapshot', 'variation_id.state')
    def _impact(self):
        for l in self:
            v = l.variation_id
            quote = l._quote(False) if v.state == 'draft' or not v.proposal_snapshot else next(
                x for x in json.loads(v.proposal_snapshot)['lines'] if x['id'] == l._origin.id)
            for key in ('current_authorized_quantity', 'current_measured_quantity', 'current_excess_quantity',
                        'current_unmeasured_quantity', 'revised_quantity', 'current_item_amount',
                        'proposed_item_amount', 'financial_impact', 'schedule'):
                l[key] = quote[key]
