# Copyright 2026 Golok Technology. License OPL-1.
import json

from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import AccessError, ValidationError
from odoo.tools import format_amount

from .boq import PREFIX
from .ledger import CommercialContract
from .proposal import inputs
from .variation import PENDING


class Compare(models.TransientModel):
    _name = 'gt.boq.compare'
    _description = 'Compare approved BOQs'

    contract_id = fields.Many2one('gt.boq.contract', required=True)
    company_id = fields.Many2one(related='contract_id.company_id', store=True)
    before_id = fields.Many2one('gt.boq.revision', required=True, domain="[('contract_id','=',contract_id)]")
    after_id = fields.Many2one('gt.boq.revision', required=True, domain="[('contract_id','=',contract_id)]")
    comparison = fields.Html(compute='_comparison')
    _inputs = {'contract_id', 'before_id', 'after_id'}

    @api.model_create_multi
    def create(self, vals_list):
        for v in vals_list:
            inputs(self, v, self._inputs)
        records = super().create(vals_list)
        records._validate()
        return records

    def write(self, vals):
        inputs(self, vals, self._inputs - {'contract_id'})
        result = super().write(vals)
        self._validate()
        return result

    def _validate(self):
        for w in self:
            w.contract_id.check_access('read')
            (w.before_id | w.after_id).check_access('read')
            if any(r.contract_id != w.contract_id for r in w.before_id | w.after_id):
                raise ValidationError('Compare revisions from one contract.')

    def _rows(self):
        self._validate()
        before = {r.work_item_id.code: r for r in self.before_id.line_ids}
        after = {r.work_item_id.code: r for r in self.after_id.line_ids}
        empty = self.env['gt.boq.revision.line']
        currency = self.contract_id.currency_id

        def terms(line):
            schedule = ', '.join(f'{q} × {rate}' for _, q, rate in json.loads(line.rate_schedule_snapshot or '[]'))
            return (line.authorized_quantity or 0, schedule or '—', format_amount(self.env, line.authorized_amount or 0, currency))

        for code in sorted(before.keys() | after.keys()):
            a, b = before.get(code, empty), after.get(code, empty)
            change = currency.round((b.authorized_amount or 0) - (a.authorized_amount or 0))
            yield (code, *terms(a), *terms(b), format_amount(self.env, change, currency))

    @api.depends('before_id', 'after_id', 'contract_id')
    def _comparison(self):
        for w in self:
            w.comparison = False
            if w.before_id and w.after_id:
                head = ('Code', 'Previous qty', 'Previous rates', 'Previous amount',
                        'New qty', 'New rates', 'New amount', 'Change')
                rows = Markup('').join(Markup('<tr>%s</tr>') % Markup('').join(
                    Markup('<td>%s</td>') % x for x in row) for row in (head, *w._rows()))
                w.comparison = Markup('<div class="table-responsive"><table class="table">%s</table></div>') % rows


class ContractSummary(models.Model):
    _inherit = 'gt.boq.contract'

    _summary = {'variation_count', 'internal_count', 'awaiting_count', 'approved_count', 'revision_count',
                'approved_additions', 'approved_deductions', 'approved_net', 'revised_amount',
                'pending_additions', 'pending_deductions'}
    _technical = CommercialContract._technical | _summary
    variation_count = fields.Integer(compute='_commercial')
    internal_count = fields.Integer(compute='_commercial')
    awaiting_count = fields.Integer(compute='_commercial')
    approved_count = fields.Integer(compute='_commercial')
    revision_count = fields.Integer(compute='_commercial')
    approved_additions = fields.Monetary(compute='_commercial')
    approved_deductions = fields.Monetary(compute='_commercial')
    approved_net = fields.Monetary(compute='_commercial')
    revised_amount = fields.Monetary(compute='_commercial')
    pending_additions = fields.Monetary(compute='_commercial')
    pending_deductions = fields.Monetary(compute='_commercial')

    @api.depends_context('uid')
    @api.depends('variation_ids.state', 'variation_ids.net_variation_amount', 'current_revision_id')
    def _commercial(self):
        visible = self.env['gt.boq.variation'].search([('contract_id', 'in', self.ids)])
        for c in self:
            all_orders = visible.filtered(lambda v: v.contract_id == c)
            approved = all_orders.filtered(lambda v: v.state == 'approved')
            pending = all_orders.filtered(lambda v: v.state in PENDING)
            c.variation_count = len(all_orders)
            c.internal_count = len(all_orders.filtered(lambda v: v.state == 'submitted'))
            c.awaiting_count = len(all_orders.filtered(lambda v: v.state == 'awaiting_client'))
            c.approved_count = len(approved)
            c.revision_count = len(c.revision_ids)
            c.approved_additions = sum(approved.mapped('addition_amount'))
            c.approved_deductions = sum(approved.mapped('deduction_amount'))
            c.approved_net = sum(approved.mapped('net_variation_amount'))
            c.revised_amount = c.current_revision_id.revised_contract_amount
            c.pending_additions = sum(pending.mapped('addition_amount'))
            c.pending_deductions = sum(pending.mapped('deduction_amount'))

    def _open_commercial(self, name, state=None):
        self.ensure_one()
        self.check_access('read')
        action = self.env['ir.actions.act_window']._for_xml_id(PREFIX + name)
        action.update(domain=[('contract_id', '=', self.id)] + ([('state', '=', state)] if state else []),
                      context={'default_contract_id': self.id})
        return action

    def action_variations(self):
        return self._open_commercial('action_variations')

    def action_internal_pending(self):
        return self._open_commercial('action_variations', 'submitted')

    def action_client_pending(self):
        return self._open_commercial('action_variations', 'awaiting_client')

    def action_approved_variations(self):
        return self._open_commercial('action_variations', 'approved')

    def action_revisions(self):
        return self._open_commercial('action_revisions')

    def action_clients(self):
        return self._open_commercial('action_clients')
