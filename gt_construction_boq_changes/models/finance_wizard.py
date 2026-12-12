# Copyright 2026 Golok Technology. License OPL-1.
from uuid import uuid4

from odoo import api, fields, models, Command
from .boq import role
from .certificate import activity, require, window
from .billing import authorized, split


class FinanceWizard(models.TransientModel):
    _name = 'gt.boq.finance.wizard'
    _description = 'Construction financial operation'

    operation = fields.Selection([('certify','Create Progress Certificate'),('approved','Approve'),
        ('draft','Return'),('rejected','Reject'),('reverse','Reverse Certification Line'),
        ('resolve','Release for recertification'),('invoice','Generate Customer Invoice'),
        ('credit','Create BOQ Credit Note'),('release','Release for rebilling'),
        ('review','Hold for certification review'),('dispute','Maintain dispute hold')],required=True)
    contract_id = fields.Many2one('gt.boq.contract',required=True,domain="[('state','=','active')]")
    company_id = fields.Many2one(related='contract_id.company_id', store=True)
    currency_id = fields.Many2one(related='contract_id.currency_id')
    certificate_id = fields.Many2one('gt.boq.certificate',domain="[('contract_id','=',contract_id)]")
    segment_id = fields.Many2one('gt.boq.certificate.line',domain="[('contract_id','=',contract_id),('certificate_id.state','=','approved')]")
    allocation_id = fields.Many2one('gt.boq.billing.allocation',domain="[('contract_id','=',contract_id),('source_id','!=',False),('move_id.state','=','posted')]")
    original_id = fields.Many2one('account.move',domain="[('boq_contract_id','=',contract_id),('move_type','=','out_invoice'),('state','=','posted')]")
    date = fields.Date(required=True,default=fields.Date.context_today)
    period_start = fields.Date(default=fields.Date.context_today)
    period_end = fields.Date(default=fields.Date.context_today)
    section_code = fields.Char()
    work_ids = fields.Many2many('gt.boq.work.item',domain="[('contract_id','=',contract_id)]")
    journal_id = fields.Many2one('account.journal',domain="[('company_id','=',company_id),('type','=','sale')]")
    term_id = fields.Many2one('account.payment.term',domain="['|',('company_id','=',False),('company_id','=',company_id)]")
    reference = fields.Char()
    evidence = fields.Text(string='Reason and supporting evidence')
    entry_ids = fields.One2many('gt.boq.finance.entry','wizard_id')
    confirmed = fields.Boolean()
    preview = fields.Text(readonly=True)
    operation_key = fields.Char(default=lambda s:uuid4().hex, required=True, readonly=True)

    def _check(self):
        self.ensure_one()
        self.check_access('write')
        self.contract_id.check_access('read')
        for r in (self.certificate_id, self.segment_id, self.allocation_id, self.work_ids):
            if r:
                r.check_access('read')
                require(r.contract_id == self.contract_id, 'Sources must belong to this contract.')

    def action_load(self):
        self._check()
        op = self.operation
        c = self.contract_id
        if op == 'certify':
            role(self.env,'surveyor')
            events = c.work_item_ids.event_ids.filtered(lambda e: e.allocated > 0 and e.certifiable > 0 and
                self.period_end and e.source_id.measurement_date <= self.period_end)
            data = [(e,False,False) for e in events]
        elif op == 'invoice':
            authorized(self.env)
            lines = self.certificate_id.line_ids if self.certificate_id else c.segment_ids
            data = [(l.allocation_event_id,l.id,False) for l in lines if l.active_segment and l.available_qty]
        else:
            authorized(self.env)
            require(op == 'credit' and self.original_id and self.original_id.boq_contract_id == c, 'Choose the source invoice.')
            data = [(a.allocation_event_id,a.certificate_line_id.id,a.id)
                    for a in self.original_id.boq_allocation_ids if a.refundable_qty]
        self.write(dict(entry_ids=[Command.clear()]+[Command.create(dict(event_id=e.id,segment_id=l,source_id=a))
            for e,l,a in data if (not self.work_ids or e.work_item_id in self.work_ids) and
            (not self.section_code or e.work_item_id.section_code == self.section_code)],confirmed=False,preview=False))
        return dict(window(self),target='new')

    def _bill(self):
        credit = self.operation == 'credit'
        require(credit == bool(self.original_id),
                'Select a posted source invoice only for a credit note.')
        selected = self.entry_ids.filtered('quantity')
        selected.check_access('read')
        require(all(x.segment_id and bool(x.source_id) == credit and
            x.event_id == x.segment_id.allocation_event_id and
            (not self.certificate_id or x.segment_id.certificate_id == self.certificate_id) for x in selected),
            'Reload eligible certificate lines.')
        return self.env['gt.boq.billing.allocation']._reserve(self.contract_id,
            [(x.segment_id, x.source_id, x.quantity) for x in selected], self.date, self.journal_id,
            self.term_id, self.reference or '', self.original_id if credit else self.env['account.move'],
            self.evidence or '', self.operation_key)

    def action_preview(self):
        self._check()
        require(self.operation in ('invoice','credit'), 'Select billing.')
        with self.env.cr.savepoint() as sp:
            move = self._bill()
            preview = f'{move.currency_id.name}   Untaxed {move.amount_untaxed}   Tax {move.amount_tax}   Total {move.amount_total}'
            preview += '\n' + ', '.join(move.invoice_line_ids.tax_ids.mapped('name'))
            sp.rollback()
        self.write(dict(preview=preview,confirmed=False))
        return dict(window(self),target='new')

    def action_confirm(self):
        self._check()
        require(self.confirmed, 'Confirm the selected quantities and operation.')
        with self.env.cr.savepoint():
            self.lock_for_update()
            self.invalidate_recordset()
            op, c = self.operation, self.contract_id
            evidence, ref = (self.evidence or '').strip(), (self.reference or '').strip()
            result = False
            if op in ('invoice','credit'):
                result = window(self._bill())
            elif op in ('certify','reverse'):
                reverse = self.segment_id if op == 'reverse' else None
                if op == 'reverse':
                    require(reverse and ref and evidence, 'Select the segment and provide a reason and evidence.')
                    evidence = ref+' / '+evidence
                dates = dict(certificate_date=self.date, period_start=self.period_start, period_end=self.period_end)
                require(all(dates.values()), 'Enter the reporting period.')
                entries = [(reverse.allocation_event_id,reverse.quantity)] if reverse else [
                    (x.event_id,x.quantity) for x in self.entry_ids if x.quantity]
                result = window(self.env['gt.boq.certificate']._prepare(c,entries,dates,evidence,
                                None if reverse else ref,reverse))
            elif op == 'resolve':
                role(self.env,'manager')
                c._finance_lock()
                l = self.segment_id
                require(l and l.on_hold and evidence and ref, 'Choose a held reversal and document the review.')
                c._audit_finance('resolved', line=l, reason=ref+' / '+evidence,event_key=f'hold/{l.id}')
                activity(l.certificate_id,'hold')
            elif op in ('approved','draft','rejected'):
                require(self.certificate_id, 'Select the submitted certificate to review.')
                self.certificate_id._transition(op,evidence,ref)
            else:
                require(self.allocation_id, 'Select the posted credit allocation.')
                self.allocation_id._dispose(op,evidence,ref)
            self.unlink()
            return result


class Entry(models.TransientModel):
    _name = 'gt.boq.finance.entry'
    _description = 'Proposed BOQ quantity'

    wizard_id = fields.Many2one('gt.boq.finance.wizard',required=True,ondelete='cascade')
    contract_id = fields.Many2one(related='wizard_id.contract_id',store=True)
    company_id = fields.Many2one(related='contract_id.company_id',store=True)
    currency_id = fields.Many2one(related='contract_id.currency_id')
    event_id = fields.Many2one('gt.boq.allocation.event',required=True)
    segment_id = fields.Many2one('gt.boq.certificate.line')
    source_id = fields.Many2one('gt.boq.billing.allocation')
    measurement_id = fields.Many2one(related='event_id.source_id.measurement_id')
    variation_id = fields.Many2one(related='event_id.origin_variation_id')
    work_item_id = fields.Many2one(related='event_id.work_item_id')
    uom_id = fields.Many2one(related='work_item_id.uom_id')
    rate = fields.Float(related='event_id.rate')
    allocated = fields.Float(related='event_id.net_allocated')
    certified = fields.Float(related='event_id.certified')
    segment_qty = fields.Float(related='segment_id.quantity',string='Certified quantity')
    reserved = fields.Float(related='segment_id.reserved_qty')
    billed = fields.Float(related='segment_id.net_qty')
    invoiced = fields.Float(related='source_id.quantity',string='Original invoiced quantity')
    posted_credit = fields.Float(related='source_id.posted_credit')
    pending_credit = fields.Float(related='source_id.pending_credit')
    refundable_amount = fields.Monetary(related='source_id.refundable_amount')
    quantity = fields.Float()
    available = fields.Float(compute='_estimate')
    carried_forward = fields.Boolean(compute='_estimate')
    estimate = fields.Monetary(compute='_estimate')

    @api.constrains('wizard_id','event_id','segment_id','source_id')
    def _check_sources(self):
        for records in (self.event_id, self.segment_id, self.source_id):
            records.check_access('read')
        for x in self:
            for r in (x.event_id,x.segment_id,x.source_id):
                if r:
                    require(r.contract_id == x.contract_id,'Cross-contract selection.')

    @api.depends('quantity','event_id','segment_id','source_id','wizard_id.period_start')
    def _estimate(self):
        for x in self:
            l,a = x.segment_id,x.source_id
            x.carried_forward = bool(x.wizard_id.period_start and x.event_id.source_id.measurement_date and
                                     x.event_id.source_id.measurement_date < x.wizard_id.period_start)
            x.available = a.refundable_qty if a else l.available_qty if l else x.event_id.certifiable
            x.estimate = split(x.uom_id,x.currency_id,x.quantity,x.available,
                a.refundable_amount if a else l.available_amount) if l and x.quantity else x.currency_id.round(x.rate*x.quantity)
