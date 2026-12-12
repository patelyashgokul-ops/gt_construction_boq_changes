# Copyright 2026 Golok Technology. License OPL-1.
from markupsafe import Markup
from odoo import api, fields, models
from odoo.exceptions import UserError
from odoo.tools import format_amount

from .boq import role
from .certificate import activity, require
from .ledger import Frozen
from .commercial_ui import ContractSummary


class Contract(models.Model):
    _inherit = 'gt.boq.contract'

    dedication_ids = fields.One2many('gt.boq.dedication','contract_id', readonly=True)
    segment_ids = fields.One2many('gt.boq.certificate.line','contract_id', readonly=True)
    exception_ids = fields.One2many('gt.boq.billing.exception','contract_id', readonly=True)
    _technical = ContractSummary._technical | {'dedication_ids','segment_ids','exception_ids','financial_breakdown'}
    financial_breakdown = fields.Html(compute='_breakdown')
    certified_amount = fields.Monetary(compute='_finance')
    reserved_amount = fields.Monetary(compute='_finance')
    posted_amount = fields.Monetary(compute='_finance')
    credited_amount = fields.Monetary(compute='_finance')
    held_amount = fields.Monetary(compute='_finance')
    net_amount = fields.Monetary(compute='_finance')
    available_amount = fields.Monetary(compute='_finance')
    uncertified_amount = fields.Monetary(compute='_finance')
    allocated_value = fields.Monetary(compute='_finance')
    uncertified_allocated = fields.Monetary(compute='_finance')
    certification_percent = fields.Float(compute='_finance')
    billing_percent = fields.Float(compute='_finance')

    @api.depends_context('lang', 'uid')
    @api.depends('segment_ids.available_amount', 'segment_ids.certificate_id.state')
    def _breakdown(self):
        """Group the same balances as the contract without mixing tax or payments."""
        for c in self:
            lines = c.segment_ids.filtered(lambda l: l.certificate_id.state == 'approved')
            tables = []
            for title, key in [('Section','section_code'), ('Work item','work_item_id'),
                               ('Rate tranche','tranche_id'), ('Certificate','certificate_id')]:
                rows = []
                for group, segments in lines.grouped(key).items():
                    if key == 'tranche_id':
                        label = f'{group.work_item_id.code} / #{group.id} × {group.rate}'
                    else:
                        label = group if key == 'section_code' else group.display_name
                    # Reversals retire entitlement on the original certificate.
                    amounts = [sum(segments.filtered('active_segment').mapped('amount'))]
                    amounts.extend(sum(segments.mapped(field)) for field in (
                        'reserved_amount','posted_amount','credited_amount','net_amount',
                        'held_amount','available_amount'))
                    cells = Markup('').join(Markup('<td>%s</td>') % format_amount(
                        self.env, value, c.currency_id) for value in amounts)
                    rows.append(Markup('<tr><th>%s</th>%s</tr>') % (label, cells))
                if rows:
                    tables.append(Markup(
                        '<h4>%s</h4><table class="table table-sm"><thead><tr><th>Source</th>'
                        '<th>Net certified</th><th>Draft</th><th>Posted</th><th>Credits</th>'
                        '<th>Net billed</th><th>Held</th><th>Available</th></tr></thead>'
                        '<tbody>%s</tbody></table>') % (title, Markup('').join(rows)))
            c.financial_breakdown = Markup('').join(tables)

    @api.depends('segment_ids.available_amount','segment_ids.certificate_id.state','revised_amount',
                 'work_item_ids.tranche_ids.allocated')
    def _finance(self):
        for c in self:
            rounded = c.currency_id.round
            lines = c.segment_ids.filtered(lambda l: l.certificate_id.state == 'approved')
            c.certified_amount = rounded(sum(lines.mapped('amount')))
            for name in ('reserved_amount','posted_amount','credited_amount','net_amount','held_amount','available_amount'):
                c[name] = rounded(sum(lines.mapped(name)))
            c.allocated_value = rounded(sum(rounded(sum(t.allocated*t.rate for t in i.tranche_ids)) for i in c.work_item_ids))
            c.uncertified_allocated = rounded(c.allocated_value-c.certified_amount)
            c.uncertified_amount = rounded(c.revised_amount-c.certified_amount)
            ratio = 100/c.revised_amount if c.revised_amount else 0
            c.certification_percent = c.certified_amount * ratio
            c.billing_percent = c.net_amount * ratio

    def action_breakdown(self):
        self.ensure_one()
        self.check_access('read')
        view = self.env.ref('gt_construction_boq_changes.p4_breakdown')
        return dict(type='ir.actions.act_window', name='Untaxed certification and billing',
                    res_model=self._name, res_id=self.id, views=[(view.id,'form')], target='new')

    def action_dedicate(self):
        self.ensure_one()
        role(self.env, 'manager')
        with self.env.cr.savepoint():
            self._finance_lock()
            require(self.sale_order_id, 'Select a linked order.')
            self.sale_order_id._guard_native()
            self.env['gt.boq.dedication']._insert(dict(contract_id=self.id,order_id=self.sale_order_id.id))._validate_order()
            self._audit_finance('Dedicated order', reason=self.sale_order_id.display_name)
        return True

    def action_reconcile(self):
        self.ensure_one()
        role(self.env,'manager','billing')
        self._finance_lock()
        issues = {}
        for move in self.env['account.move'].sudo().search([('boq_contract_id','=',self.id)]) | self.segment_ids.sudo().billing_ids.move_id:
            try:
                move._check_boq()
            except UserError as exc:
                issues[move.id] = str(exc)
            if 'pending' in move.boq_allocation_ids.mapped('disposition'):
                issues.setdefault(move.id, 'Posted credit awaiting disposition')
        try:
            self.dedication_ids._validate_order()
            require(not self.currency_id.compare_amounts(self.certified_amount, self.net_amount+self.reserved_amount+
                self.held_amount+self.available_amount), 'Certificate totals do not reconcile.')
        except UserError as exc:
            issues[False] = str(exc)
        for old in self.exception_ids.filtered(lambda e: not e.resolved):
            if issues.get(old.move_id.id) == old.name:
                issues.pop(old.move_id.id)
            else:
                super(Frozen, old.sudo()).write({'resolved':True})
                self._audit_finance('Reconciled', reason=old.name, move_id=old.move_id.id)
        for mid, reason in issues.items():
            m = self.env['account.move'].sudo().browse(mid)
            expected = sum(m.boq_allocation_ids.mapped('amount')) if mid else self.certified_amount
            actual = m.amount_untaxed if mid else self.reserved_amount+self.net_amount+self.held_amount+self.available_amount
            self.env['gt.boq.billing.exception']._insert(dict(contract_id=self.id, move_id=mid,
                name=reason, expected=expected, actual=actual, difference=actual-expected))
            self._audit_finance('Exception', reason=reason, move_id=mid)
        activity(self, 'integrity', 'Review billing exceptions' if self.exception_ids.filtered(lambda e: not e.resolved) else None)
        return dict(type='ir.actions.act_window', res_model='gt.boq.billing.exception',view_mode='list,form',
                    domain=[('contract_id','=',self.id)])


class BillingException(models.Model):
    _name = 'gt.boq.billing.exception'
    _description = 'Billing discrepancy'
    _inherit = 'gt.boq.frozen'

    name = fields.Char(required=True)
    move_id = fields.Many2one('account.move', ondelete='restrict')
    expected = fields.Monetary()
    actual = fields.Monetary()
    difference = fields.Monetary()
    responsible_id = fields.Many2one(related='contract_id.manager_id')
    resolved = fields.Boolean()
