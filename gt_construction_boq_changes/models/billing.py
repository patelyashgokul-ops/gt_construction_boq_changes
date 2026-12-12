# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, fields, models, Command
from odoo.exceptions import AccessError, ValidationError

from .boq import role
from .certificate import activity, require, quantity
from .measurement import canonical

_INTERNAL = object()


def authorized(env):
    role(env, 'billing')
    if not env.user.has_group('account.group_account_invoice'):
        raise AccessError('Standard accounting invoice permissions are required.')


def split(unit, currency, q, remaining, value):
    quantity(unit, q, remaining)
    require(value >= 0, 'Negative entitlement. Review reconciliation.')
    return value if not unit.compare(q, remaining) else currency.round(value*q/remaining)


class Billing(models.Model):
    _name = 'gt.boq.billing.allocation'
    _description = 'BOQ invoice allocation'
    _inherit = 'gt.boq.frozen'
    _rec_name = 'move_id'

    certificate_line_id = fields.Many2one('gt.boq.certificate.line', required=True, index=True, ondelete='restrict')
    certificate_id = fields.Many2one(related='certificate_line_id.certificate_id', store=True, index=True)
    work_item_id = fields.Many2one(related='certificate_line_id.work_item_id')
    allocation_event_id = fields.Many2one(related='certificate_line_id.allocation_event_id')
    tranche_id = fields.Many2one(related='certificate_line_id.tranche_id')
    uom_id = fields.Many2one(related='certificate_line_id.uom_id')
    rate = fields.Float(related='certificate_line_id.rate')
    move_id = fields.Many2one('account.move', required=True, index=True, ondelete='restrict')
    move_line_id = fields.Many2one('account.move.line', required=True, index=True, ondelete='restrict')
    rounding_line_id = fields.Many2one('account.move.line', ondelete='restrict')
    state = fields.Selection(related='move_id.state')
    source_id = fields.Many2one('gt.boq.billing.allocation', ondelete='restrict', index=True)
    credit_ids = fields.One2many('gt.boq.billing.allocation', 'source_id')
    history_ids = fields.One2many('gt.boq.finance.event', 'allocation_id')
    quantity = fields.Float(required=True, digits='Product Unit')
    amount = fields.Monetary(required=True)
    adjustment = fields.Monetary()
    accounting_snapshot = fields.Text(required=True)
    disposition = fields.Char(compute='_refund')
    refundable_qty = fields.Float(compute='_refund')
    refundable_amount = fields.Monetary(compute='_refund')
    pending_credit = fields.Float(compute='_refund')
    posted_credit = fields.Float(compute='_refund')
    _one = models.Constraint('UNIQUE(move_id, certificate_line_id)', 'Duplicate certificate segment.')
    _main = models.Constraint('UNIQUE(move_line_id)', 'Duplicate invoice line.')
    _adjust = models.Constraint('UNIQUE(rounding_line_id)', 'Duplicate adjustment.')

    @api.depends('credit_ids.move_id.state','history_ids','move_id.state')
    def _refund(self):
        for a in self:
            credits = a.sudo().credit_ids.filtered(lambda r: r.state != 'cancel')
            decisions = a.sudo().history_ids.filtered(lambda e: e.operation in ('release','review','dispute','consumed'))
            a.disposition = decisions[:1].operation or ('pending' if a.source_id and a.state == 'posted' else False)
            a.pending_credit = sum(credits.filtered(lambda r: r.state == 'draft').mapped('quantity'))
            a.posted_credit = sum(credits.filtered(lambda r: r.state == 'posted').mapped('quantity'))
            a.refundable_qty = a.uom_id.round(a.quantity - a.pending_credit - a.posted_credit)
            a.refundable_amount = a.currency_id.round(a.amount - sum(credits.mapped('amount')))

    def _dispose(self, decision, reason, reference):
        self.ensure_one()
        role(self.env,'manager')
        self.check_access('read')
        c = self.contract_id
        c._finance_lock()
        require(self.source_id and self.state == 'posted' and self.certificate_line_id.active_segment and
                self.disposition not in ('release', decision) and decision in ('review','dispute','release')
                and reason.strip() and reference.strip(), 'Choose a new disposition and document the decision.')
        self.move_id.sudo()._check_boq()
        c._audit_finance(decision, allocation=self, previous_state=self.disposition, new_state=decision,
                         reason=reference+' / '+reason)
        activity(c, f'credit {self.id}', 'Review held credit' if decision != 'release' else None)
        self.certificate_id._remind()

    @api.model
    def _reserve(self, c, requests, date, journal, term, reference, original, evidence, key):
        authorized(self.env)
        c._finance_lock()
        company, cur = c.company_id, c.currency_id
        require(company in self.env.companies and requests and date, 'Check active company, date and invoice lines.')
        if c.sale_order_id:
            require(c.dedication_ids, 'Confirm dedicated sales order ownership first.')
            c.dedication_ids._validate_order()
        # Recheck the complete source documents, including other lines sharing
        # their rounding or tax totals, before extending an entitlement.
        segments = self.env['gt.boq.certificate.line'].browse([l.id for l, _, _ in requests])
        segments.check_access('read')
        require(segments.contract_id == c, 'Select certificate lines from this contract only.')
        segments.billing_ids.move_id._check_boq()
        moves = self.env['account.move'].with_context({}).with_company(company)
        moves.check_access('create')
        customer = c.partner_id.with_company(company)
        fiscal = moves.env['account.fiscal.position']._get_fiscal_position(
            customer, delivery=customer.browse(customer.address_get(['delivery'])['delivery']))
        if original:
            original.ensure_one()
            original.check_access('read')
            require(original.boq_contract_id == c and original.state == 'posted' and original.move_type == 'out_invoice'
                    and reference.strip() and evidence.strip(), 'Choose one posted BOQ invoice and document the credit.')
            original._check_boq()
            journal, fiscal, term = original.journal_id, original.fiscal_position_id, original.invoice_payment_term_id
        journal.check_access('read')
        term.check_access('read')
        require(journal and journal.type == 'sale' and journal.company_id == company and
                (not journal.currency_id or journal.currency_id == cur) and
                (not term.company_id or term.company_id == company), 'Select compatible sales journal and terms.')
        commands, rows, seen, origins = [], [], set(), set()
        for line, source, q in requests:
            line.ensure_one()
            require(line.id not in seen and line.contract_id == c and line.active_segment and
                    bool(source) == bool(original) and line.allocation_event_id.certifiable >= 0,
                    'Choose distinct approved segments from this contract.')
            seen.add(line.id)
            product = line.product_id.with_company(company)
            require(product.type == 'service' and (not product.company_id or product.company_id == company),
                    'Use a compatible service product.')
            if source:
                source.check_access('read')
                require(source.move_id == original and source.certificate_line_id == line, 'Incorrect credit source.')
                available, value = source.refundable_qty, source.refundable_amount
                account = source.move_line_id.account_id
            else:
                available, value = line.available_qty, line.available_amount
                account = product.product_tmpl_id.get_product_accounts(fiscal_pos=fiscal)['income']
            require(account, 'Configure the service income account in this company.')
            amount = split(line.uom_id, cur, q, available, value)
            diff = cur.round(amount-cur.round(q*line.rate))
            require(abs(diff) <= cur.rounding + 1e-10, 'Rounding exceeds one currency increment. Combine remaining quantities.')
            origins.add(line.certificate_id.name)
            vals = dict(product_id=product.id, product_uom_id=line.uom_id.id, account_id=account.id,
                        name=f'{line.certificate_id.name} / {line.work_item_id.display_name}', quantity=q,
                        price_unit=line.rate, discount=0, sequence=len(commands)+1)
            if source:
                vals['tax_ids'] = [Command.set(source.move_line_id.tax_ids.ids)]
            commands.append(Command.create(vals))
            if diff:
                commands.append(Command.create(dict(vals, name='BOQ Billing Rounding', quantity=1,
                                                     price_unit=diff, sequence=len(commands)+1)))
            rows.append(dict(contract_id=c.id, certificate_line_id=line.id, source_id=source.id,
                             quantity=q, amount=amount, adjustment=diff, seq=vals['sequence']))
        require(not moves.search_count([('boq_operation','=',key)]), 'This operation already has an invoice.')
        vals = dict(move_type='out_refund' if original else 'out_invoice', partner_id=customer.id,
            company_id=company.id, currency_id=cur.id, journal_id=journal.id, invoice_date=date,
            invoice_payment_term_id=(term or customer.property_payment_term_id).id, invoice_origin=', '.join(sorted(origins)),
            ref=reference, fiscal_position_id=fiscal.id, invoice_line_ids=commands, reversed_entry_id=original.id,
            boq_contract_id=c.id, boq_operation=key)
        move = moves.with_context(boq_internal=_INTERNAL).create(vals).with_env(moves.env)
        by_seq = {l.sequence:l for l in move.invoice_line_ids}
        for row in rows:
            seq = row.pop('seq')
            main = by_seq[seq]
            row.update(move_id=move.id, move_line_id=main.id, accounting_snapshot=main._boq_snapshot(),
                       rounding_line_id=by_seq[seq+1].id if row['adjustment'] else False)
        self._insert(rows)
        move._boq_event('draft', reason=(reference+' / '+evidence) if original else reference)
        move._check_boq()
        return move


class AccountMove(models.Model):
    _inherit = 'account.move'

    boq_contract_id = fields.Many2one('gt.boq.contract', readonly=True, copy=False, index=True, ondelete='restrict')
    boq_operation = fields.Char(readonly=True, copy=False)
    boq_allocation_ids = fields.One2many('gt.boq.billing.allocation','move_id', readonly=True, copy=False)
    _boq_once = models.Constraint('UNIQUE(boq_operation)', 'Duplicate BOQ operation.')

    @api.model_create_multi
    def create(self, vals_list):
        internal = self.env.context.get('boq_internal') is _INTERNAL
        if not internal:
            for v in vals_list:
                require(not any(k in v or self.env.context.get('default_'+k) for k in
                    ('boq_contract_id','boq_operation','boq_allocation_ids')), 'Use BOQ invoice generation.')
        moves = super().create(vals_list)
        if not internal:
            require(not moves.boq_contract_id and not moves.reversed_entry_id.boq_contract_id,
                    'Use the quantity-linked BOQ credit wizard.')
        return moves

    def write(self, vals):
        if self.env.context.get('boq_internal') is not _INTERNAL:
            require(not {'boq_contract_id','boq_operation','boq_allocation_ids'} & vals.keys(), 'Protected BOQ links.')
            if vals.get('reversed_entry_id'):
                require(not self.browse(vals['reversed_entry_id']).boq_contract_id, 'Use a BOQ credit note.')
            protected = {'partner_id','partner_shipping_id','company_id','currency_id','move_type','state',
                'invoice_line_ids','line_ids','invoice_date','journal_id','invoice_payment_term_id','date',
                'fiscal_position_id','invoice_currency_rate','reversed_entry_id','tax_totals','invoice_origin',
                'auto_post','amount_untaxed','amount_total','invoice_cash_rounding_id','quick_edit_total_amount'}
            if protected & vals.keys() and self.boq_contract_id:
                raise AccessError('Cancel and regenerate a draft or use a quantity-linked BOQ credit note.')
        return super().write(vals)

    def unlink(self):
        require(not self.boq_contract_id, 'Retain BOQ accounting history.')
        return super().unlink()

    def copy(self, default=None):
        require(not self.boq_contract_id, 'Generate a new draft from eligible BOQ quantities.')
        return super().copy(default)

    def action_boq_sources(self):
        self.ensure_one()
        self.check_access('read')
        role(self.env, 'viewer')
        require(self.boq_contract_id, 'No BOQ source.')
        self.boq_contract_id.check_access('read')
        self.boq_allocation_ids.check_access('read')
        return dict(type='ir.actions.act_window', name='Progress Certificates',
                    res_model='gt.boq.certificate', view_mode='list,form',
                    domain=[('id','in',self.boq_allocation_ids.certificate_id.ids)])

    def button_draft(self):
        require(not self.boq_contract_id, 'Use BOQ credit notes for posted work.')
        return super().button_draft()

    def _reverse_moves(self, default_values_list=None, cancel=False):
        require(not self.boq_contract_id, 'Use Create BOQ Credit Note.')
        return super()._reverse_moves(default_values_list, cancel)

    def _check_boq(self, *, cancelling=False):
        for m in self:
            c, cur, rows = m.boq_contract_id, m.currency_id, m.boq_allocation_ids
            refund = m.move_type == 'out_refund'
            require(c and rows and c.company_id == m.company_id and c.currency_id == cur and
                    c.partner_id == m.partner_id and m.move_type in ('out_invoice','out_refund') and
                    not m.sudo().invoice_line_ids.sale_line_ids and
                    m.invoice_line_ids == rows.move_line_id | rows.rounding_line_id and
                    not cur.compare_amounts(m.amount_untaxed, sum(rows.mapped('amount'))),
                    'Invoice header, lines or untaxed amount disagree with BOQ allocations.')
            for a in rows:
                l, main, adj = a.certificate_line_id, a.move_line_id, a.rounding_line_id
                events = a.history_ids.filtered(lambda e: e.operation in ('draft','posted','cancel'))
                require(events and events[0].operation == m.state and a.contract_id == c and l.contract_id == c and
                        (l.active_segment or m.state != 'draft') and l.allocation_event_id.certifiable >= 0 and
                        min(l.available_qty,l.net_qty,l.available_amount,l.net_amount,a.refundable_qty,a.refundable_amount)>=0,
                        'Invalid BOQ state or insufficient entitlement.')
                require(bool(a.source_id) == refund and (not refund or (
                    a.source_id.move_id == m.reversed_entry_id and m.reversed_entry_id.state == 'posted' and
                    a.source_id.certificate_line_id == l and a.source_id.refundable_qty >= 0 and
                    a.source_id.refundable_amount >= 0 and a.source_id.accounting_snapshot == a.accounting_snapshot)),
                    'Invalid original invoice or excess credit.')
                require(main.product_id == l.product_id and main.product_uom_id == l.uom_id and
                        main.quantity == a.quantity and main.price_unit == l.rate and not main.discount and
                        main._boq_snapshot() == a.accounting_snapshot and not any(main.tax_ids.mapped('price_include')),
                        'Check quantity, historical price, account and taxes. Use tax-exclusive sales taxes.')
                # Current mappings govern posting. An unchanged, fully reconciled
                # reservation can still be cancelled after the product is remapped.
                if m.state == 'draft' and not refund and not cancelling:
                    require(main.account_id == main.product_id.with_company(m.company_id).product_tmpl_id.get_product_accounts(
                        fiscal_pos=m.fiscal_position_id)['income'] and main.tax_ids == main._get_computed_taxes(),
                        'Accounting mappings changed. Regenerate the draft.')
                require(bool(adj) == bool(a.adjustment) and (not adj or (adj.name == 'BOQ Billing Rounding'
                    and adj.quantity == 1 and not adj.discount and adj.price_unit == a.adjustment and
                    adj._boq_snapshot() == a.accounting_snapshot)) and
                    not cur.compare_amounts(main.price_subtotal + (adj.price_subtotal or 0), a.amount),
                    'Standard subtotals cannot represent the exact entitlement. Check currency and tax settings.')

    def _boq_event(self, state, reason=''):
        for m in self:
            c = m.boq_contract_id
            require(m.state == state, 'Accounting did not reach the requested state.')
            rows = m.boq_allocation_ids
            self.env['gt.boq.finance.event']._insert([dict(contract_id=c.id, operation=state, actor_id=self.env.uid,
                move_id=m.id, allocation_id=a.id, line_id=a.certificate_line_id.id, certificate_id=a.certificate_id.id,
                quantity=a.quantity, amount=a.amount, previous_state='draft' if state != 'draft' else False,
                new_state=state, reason=reason, event_key=f'{a.id}/{state}') for a in rows])
            rows.certificate_id._remind()
            activity(c, f'move {m.id}', 'Review draft for posting' if state == 'draft' else None, 'billing')
            if state == 'posted' and m.move_type == 'out_refund':
                for a in rows:
                    activity(c, f'credit {a.id}', 'Decide posted credit disposition')

    def _boq_before(self, *, cancelling=False):
        authorized(self.env)
        self.check_access('write')
        self.boq_contract_id._finance_lock()
        self.boq_contract_id.dedication_ids._validate_order()
        self.sorted('id').lock_for_update()
        require(all(m.state == 'draft' for m in self), 'Only active BOQ drafts are eligible.')
        self._check_boq(cancelling=cancelling)

    def _post(self, soft=True):
        linked = self.filtered('boq_contract_id')
        if not linked:
            return super()._post(soft)
        with self.env.cr.savepoint():
            linked._boq_before()
            posted = super(AccountMove, self.with_context(boq_internal=_INTERNAL))._post(soft).with_env(self.env)
            linked._boq_event('posted')
            linked._check_boq()
            return posted

    def button_cancel(self):
        linked = self.filtered('boq_contract_id')
        if not linked:
            return super().button_cancel()
        with self.env.cr.savepoint():
            linked._boq_before(cancelling=True)
            result = super(AccountMove, self.with_context(boq_internal=_INTERNAL)).button_cancel()
            linked._boq_event('cancel')
            linked._check_boq()
            return result


class MoveLine(models.Model):
    _inherit = 'account.move.line'

    def _boq_snapshot(self):
        return canonical([self.account_id.id, [(t.id,t.amount_type,t.amount,t.price_include)
                                               for t in self.tax_ids.sorted('id')]])

    @api.model_create_multi
    def create(self, vals_list):
        lines = super().create(vals_list)
        if self.env.context.get('boq_internal') is not _INTERNAL:
            require(not lines.move_id.boq_contract_id, 'Cannot insert BOQ invoice lines.')
        return lines

    def write(self, vals):
        if self.env.context.get('boq_internal') is not _INTERNAL:
            protected = {'move_id','product_id','product_uom_id','quantity','price_unit','discount','tax_ids',
                'price_subtotal','price_total','balance','amount_currency','debit','credit','account_id','currency_id',
                'display_type','sale_line_ids','partner_id','company_id','tax_repartition_line_id','name'}
            if protected & vals.keys():
                target = self.env['account.move'].browse(vals.get('move_id') or [])
                require(not (self.move_id | target).boq_contract_id, 'Cannot modify BOQ accounting lines.')
        return super().write(vals)

    def unlink(self):
        if self.env.context.get('boq_internal') is not _INTERNAL:
            require(not self.move_id.boq_contract_id, 'Cannot remove BOQ accounting lines.')
        return super().unlink()

    @api.constrains('sale_line_ids')
    def _protect_sales(self):
        self.sudo().sale_line_ids.order_id._guard_native()


class DedicatedOrder(models.Model):
    _name = 'gt.boq.dedication'
    _inherit = 'gt.boq.frozen'
    _description = 'Dedicated BOQ sales reference'

    order_id = fields.Many2one('sale.order', required=True, ondelete='restrict')
    _once = models.Constraint('UNIQUE(order_id)', 'Order already dedicated.')
    _contract = models.Constraint('UNIQUE(contract_id)', 'Contract already dedicated.')

    def _validate_order(self):
        for d in self.sudo():
            o, c = d.order_id, d.contract_id
            require(o == c.sale_order_id and o.partner_id == c.partner_id and o.currency_id == c.currency_id
                    and o.company_id == c.company_id and not o.order_line.invoice_lines and not o.invoice_ids
                    and not o.order_line.filtered('is_downpayment') and not self.env['gt.boq.contract'].sudo().with_context(
                        active_test=False).search_count([('sale_order_id','=',o.id),('id','!=',c.id)]),
                    'Use an exclusive reference order without prior billing, advances or other contracts.')


class SaleOrder(models.Model):
    _inherit = 'sale.order'

    boq_generation = fields.Integer(copy=False, readonly=True)

    def _guard_native(self, touch=True):
        if self:
            orders = self.sudo().sorted('id')
            orders.lock_for_update()
            require(not self.env['gt.boq.dedication'].sudo().search_count([('order_id','in',self.ids)]),
                    'This dedicated order is billed through BOQ certificates.')
            if touch:
                for order in orders:
                    super(SaleOrder, order).write({'boq_generation': order.boq_generation + 1})

    def _create_invoices(self, final=False, grouped=False):
        self._guard_native(touch=False)
        return super()._create_invoices(final=final, grouped=grouped)

    def write(self, vals):
        if {'partner_id','currency_id','company_id','pricelist_id'} & vals.keys():
            self._guard_native(touch=False)
        return super().write(vals)


class SaleLine(models.Model):
    _inherit = 'sale.order.line'

    @api.constrains('invoice_lines','is_downpayment','order_id')
    def _protect_sales(self):
        require(not self.sudo().invoice_lines.move_id.boq_contract_id,
                'BOQ billing cannot be attributed to native sales lines.')
        self.sudo().filtered(lambda l: l.invoice_lines or l.is_downpayment).order_id._guard_native()

    def _prepare_invoice_line(self, **optional_values):
        self.order_id._guard_native(touch=False)
        return super()._prepare_invoice_line(**optional_values)
