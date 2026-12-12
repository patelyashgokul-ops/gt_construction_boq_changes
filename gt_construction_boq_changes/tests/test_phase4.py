# Copyright 2026 Golok Technology. License OPL-1.
import logging
import time
from unittest.mock import patch
from odoo import Command, api
from odoo.exceptions import LockError, UserError
from odoo.tests import tagged, Form, new_test_user
from .test_phase3 import VariationCase
from . import test_concurrency, test_measurement_concurrency, test_phase3
from .common import P

_logger = logging.getLogger(__name__)


def setup_chart(env):
    if not env['account.journal'].search_count([('type','=','sale'),('company_id','=',env.company.id)]):
        env.company.country_id = env.ref('base.us')
        env['account.chart.template'].try_loading('generic_coa',env.company)
    return env['account.journal'].search([('type','=','sale'),('company_id','=',env.company.id)],limit=1)


def wizard(env, c, op, **kw):
    vals = dict(contract_id=c.id,operation=op,reference='REF',evidence='Reviewed evidence',
                date='2026-07-01',period_start='2026-06-01',period_end='2026-06-30',confirmed=True)
    return env['gt.boq.finance.wizard'].create(dict(vals,**kw))


def entry(e,q,l=False,a=False):
    return Command.create(dict(event_id=e.id,quantity=q,segment_id=l,source_id=a))


@tagged('post_install','-at_install')
class TestFinance(VariationCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.journal = setup_chart(cls.env)
        cls.users['billing'].group_ids += cls.env.ref('account.group_account_invoice')

    def wiz(self, op, user=None, **kw):
        user = user or ('billing' if op in ('credit','invoice') else 'surveyor' if op == 'certify' else 'manager')
        if op=='certify' and hasattr(self,'measurement_day'):
            kw.update(date=self.measurement_day,period_start=self.measurement_day,period_end=self.measurement_day)
        return wizard(self.env(user=self.users[user]),self.c,op,**kw)

    def prepare(self,*pairs,ref=False,user='surveyor'):
        res = self.wiz('certify',user,reference=ref,entry_ids=[entry(e,q) for e,q in pairs]).action_confirm()
        return self.model('certificate',user).browse(res['res_id'])

    def certify(self,*pairs):
        cert = self.prepare(*pairs)
        cert.action_submit()
        self.wiz('approved',certificate_id=cert.id).action_confirm()
        self.assertEqual(cert.state,'approved')
        return cert

    def bill(self,*pairs,source=None,preview=False):
        wiz = self.wiz('credit' if source else 'invoice',journal_id=self.journal.id,
            original_id=source.id if source else False,entry_ids=[entry(l.allocation_event_id,q,l.id,
                source.boq_allocation_ids.filtered(lambda a:a.certificate_line_id==l).id if source else False)
                for l,q in pairs])
        if preview:
            wiz.action_preview()
            self.assertIn('Total',wiz.preview)
            wiz.confirmed=True
        return wiz.env['account.move'].browse(wiz.action_confirm()['res_id'])

    def balances(self,*expected):
        amounts = tuple(self.c[k+'_amount'] for k in ('certified','posted','credited','net','reserved','held','available'))
        self.assertEqual(amounts,expected)
        self.assertEqual(amounts[0],sum(amounts[3:]))
        _logger.info('P4 reconciliation %s',amounts)

    def test_dataset(self):
        start=time.perf_counter()
        test_phase3.TestCommercial.test_p3_t68_dataset(self)
        events=self.c.work_item_ids.event_ids.filtered(lambda e:e.allocated==10)
        self.assertEqual(len(events),500)
        self.measurement_day=events[0].source_id.measurement_date
        pairs=[(e,5) for e in events]
        tick = time.perf_counter()
        x=self.certify(*pairs)
        y=self.certify(*pairs)
        _logger.info('P6 certification %.3fs', time.perf_counter()-tick)
        self.assertEqual(len(x.line_ids|y.line_ids),1000)
        tick = time.perf_counter()
        inv=self.bill(*[(l,5) for l in x.line_ids])
        _logger.info('P6 invoice %.3fs', time.perf_counter()-tick)
        self.assertEqual(len(inv.boq_allocation_ids),500)
        self.env.invalidate_all()
        tick=time.perf_counter()
        count=self.cr.sql_log_count
        self.assertEqual(self.c.available_amount,250000)
        _logger.info('P4 PERFORMANCE 500 items, 5000 measurements, 1000 segments, 500 allocations, %.3fs total, %.3fs summary, %s queries',
                     time.perf_counter()-start,time.perf_counter()-tick,self.cr.sql_log_count-count)

        manager = self.c.with_user(self.users['manager'])
        customer = self.env['res.partner'].create({'name': 'Southbank Development'})
        project = self.env['project.project'].create(dict(name='Southbank', partner_id=customer.id,
            company_id=self.company.id, privacy_visibility='employees'))
        second = self.contract(partner_id=customer.id, project_id=project.id, currency_id=self.currency.id)
        self.item(second)
        self.approve(second)
        revisions = manager.revision_ids.sorted('revision_number')
        rule = self.model('reminder','admin').create(dict(category='Verification',days=0))
        tick = time.perf_counter()
        rule.sudo()._cron_reviews()
        _logger.info('P6 reminder sweep %.3fs', time.perf_counter()-tick)
        for label,fn in [('dashboard',lambda:manager.control_center()),
                         ('filter',lambda:manager.control_center({'id':str(manager.id)})),
                           ('form fields',lambda:manager.read(['name','item_ids','current_revision_id',
                               'original_amount','revised_amount','available_amount'])),
                           ('comparison',lambda:self.model('compare','manager').create(dict(
                               contract_id=manager.id,before_id=revisions[0].id,after_id=revisions[-1].id)).comparison),
                         ('summary',lambda:self.env['ir.actions.report'].with_user(self.users['manager'])._render_qweb_html(P+'pdf_summary',manager.ids))]:
            self.env.invalidate_all()
            tick,count = time.perf_counter(),self.cr.sql_log_count
            result = fn()
            _logger.info('P5 PERFORMANCE %s %.3fs %s queries',label,time.perf_counter()-tick,self.cr.sql_log_count-count)
            self.assertTrue(result)

    def test_concrete(self):
        self.setup_contract(unit=self.env.ref('uom.product_uom_cubic_meter'))
        m,n = self.measure(350),self.measure(180)
        self.assertEqual((self.w.measured_quantity,self.w.allocated_quantity,self.w.excess_quantity),(530,500,30))
        self.accept()
        self.assertEqual((self.w.authorized_amount,self.w.excess_quantity),(3600000,0))
        self.accept('rate',20,7500,[(self.w.tranche_ids[-1],20)])
        self.assertEqual(self.c.revised_amount,3610000)
        first = self.certify((m.line_ids.allocation_ids,350))
        a,b = n.line_ids.allocation_ids.filtered('allocated')
        second = self.certify((a,100),(b,20))
        self.assertEqual((first.amount,second.amount,second.cumulative_amount),(2275000,790000,3065000))
        before = first.approval_snapshot
        l = first.line_ids
        inv = self.bill((l,200),preview=True)
        inv.action_post()
        draft = self.bill((l,100))
        self.balances(3065000,1300000,0,1300000,650000,0,1115000)
        credit = self.bill((l,20),source=inv)
        self.balances(3065000,1300000,0,1300000,650000,0,1115000)
        credit.action_post()
        self.balances(3065000,1300000,130000,1170000,650000,130000,1115000)
        alloc = credit.boq_allocation_ids
        self.denied(self.wiz('release','billing',allocation_id=alloc.id).action_confirm)
        self.wiz('release',allocation_id=alloc.id).action_confirm()
        self.denied(self.wiz('release',allocation_id=alloc.id).action_confirm)
        self.balances(3065000,1300000,130000,1170000,650000,0,1245000)
        draft.button_cancel()
        self.denied(draft.button_cancel)
        self.balances(3065000,1300000,130000,1170000,0,0,1895000)
        self.denied(lambda:self.bill((l,171)))
        self.denied(lambda:self.approve_measurement(self.correction(m.line_ids,1)))
        self.approve_measurement(self.correction(n.line_ids,10))
        self.assertEqual((self.w.measured_quantity,self.c.original_amount,self.c.revised_amount),(520,3250000,3610000))
        self.assertEqual((first.approval_snapshot,inv.state,credit.state),(before,'posted','posted'))
        self.assertEqual(second.line_ids.mapped('rate'),[6500,7000])
        both = self.bill((l,1),*( (x,x.quantity) for x in second.line_ids))
        self.assertEqual(both.amount_untaxed,796500)
        self.assertEqual(len(both.boq_allocation_ids),3)

    def test_controls(self):
        self.setup_contract()
        m = self.measure(530)
        e,excess = m.line_ids.allocation_ids
        for q in (0,-1,float('inf'),float('nan'),501):
            self.denied(lambda:self.prepare((e,q)))
        self.denied(lambda:self.prepare((excess,1)))
        self.denied(lambda:self.prepare((e,1),(e,2)))
        self.denied(self.wiz('certify',period_end='2026-01-01',entry_ids=[entry(e,2)]).action_confirm)
        c = self.prepare((e,50),ref='PC-A',user='admin')
        self.denied(lambda:self.prepare((e,1),ref=' pc-a '))
        self.assertEqual(self.c.certified_amount,0)
        self.denied(lambda:self.bill((c.line_ids,1)))
        c.action_submit()
        self.denied(self.wiz('approved','surveyor',certificate_id=c.id).action_confirm)
        self.denied(self.wiz('approved','admin',certificate_id=c.id).action_confirm)
        other = self.certify((e,10))
        self.denied(self.wiz('approved',certificate_id=c.id).action_confirm)
        self.wiz('draft',certificate_id=c.id).action_confirm()
        c.action_submit()
        self.wiz('approved',certificate_id=c.id).action_confirm()
        self.assertEqual(e.certifiable,440)
        self.denied(lambda:self.prepare((e,441)))
        for r in (c,c.line_ids,c.history_ids):
            self.denied(r.unlink)
            self.denied(r.copy)
            self.denied(lambda:r.sudo().write({'contract_id':self.c.id}))
            self.denied(lambda:r.with_user(self.outsider).read())
        self.denied(lambda:c.write({'state':'draft'}))
        self.denied(lambda:c.write({'line_ids':[Command.clear()]}))
        self.denied(lambda:self.wiz('reverse',segment_id=other.line_ids.id).action_confirm())
        previous=self.c
        self.c=self.contract()
        self.denied(lambda:self.prepare((e,1)))
        self.c=previous
        self.denied(lambda:self.wiz('invoice','surveyor').action_load())


    def test_reversal(self):
        self.setup_contract(10,20.01)
        e = self.measure(10).line_ids.allocation_ids
        first,second = self.certify((e,.5)),self.certify((e,.5))
        self.assertEqual(self.c.certified_amount,20.01)
        def reverse(cert):
            result = self.wiz('reverse',segment_id=cert.line_ids.id).action_confirm()
            r = self.model('certificate','manager').browse(result['res_id'])
            r.action_submit()
            self.wiz('approved','admin',certificate_id=r.id).action_confirm()
            return r
        self.denied(lambda:reverse(first))
        move = self.bill((second.line_ids,.5))
        self.denied(lambda:reverse(second))
        move.button_cancel()
        r = reverse(second)
        self.assertEqual((r.amount,e.held,e.certifiable),(-second.amount,.5,9))
        self.denied(lambda:reverse(second))
        self.wiz('resolve',segment_id=r.line_ids.id).action_confirm()
        self.assertEqual((e.held,e.certifiable),(0,9.5))
        self.denied(self.wiz('resolve',segment_id=r.line_ids.id).action_confirm)

    def test_rounding_and_credit(self):
        self.setup_contract(6,20.01)
        e=self.measure(6).line_ids.allocation_ids
        x,y,z=[self.certify((e,q)) for q in (.5,.5,2)]
        self.assertEqual(self.c.certified_amount,60.03)
        adj=self.bill((y.line_ids,.5))
        self.assertEqual(adj.boq_allocation_ids.adjustment,-0.01)
        self.denied(lambda:adj.boq_allocation_ids.rounding_line_id.write({'price_unit':10}))
        adj.action_post()
        l=z.line_ids
        first=self.bill((l,.5))
        last=self.bill((l,1.5))
        self.assertEqual(first.amount_untaxed+last.amount_untaxed,z.amount)
        last.action_post()
        a=self.bill((l,.5),source=last)
        self.denied(lambda:self.bill((l,1.5),source=last))
        a.button_cancel()
        a=self.bill((l,.5),source=last)
        a.action_post()
        b=self.bill((l,1),source=last)
        b.action_post()
        self.assertEqual(last.boq_allocation_ids.refundable_amount,0)
        self.assertEqual(l.held_amount,last.amount_untaxed)
        self.assertEqual(l.available_qty,0)
        self.wiz('dispute',allocation_id=a.boq_allocation_ids.id).action_confirm()
        self.assertEqual(l.available_qty,0)
        self.wiz('review',allocation_id=a.boq_allocation_ids.id).action_confirm()

    def test_protection(self):
        self.setup_contract()
        e=self.measure(20).line_ids.allocation_ids
        l=self.certify((e,10)).line_ids
        m=self.bill((l,5))
        for vals in ({'quantity':9},{'price_unit':1},{'discount':5}):
            self.denied(lambda:m.invoice_line_ids.write(vals))
        self.denied(lambda:m.write({'invoice_line_ids':[Command.create(dict(name='Extra',price_unit=10))]}))
        self.denied(lambda:m.invoice_line_ids.copy())
        self.denied(lambda:m.write({'boq_contract_id':False}))
        self.denied(lambda:m.with_user(self.users['manager']).action_post())
        self.assertEqual(l.reserved_qty,5)
        self.denied(m.unlink)
        self.denied(lambda:m.env['account.move'].create({'boq_contract_id':self.c.id}))
        m.action_post()
        self.denied(m.button_draft)
        self.denied(m.button_cancel)
        self.denied(lambda:m._reverse_moves())
        self.denied(lambda:m.write({'state':'draft'}))
        self.assertEqual(l.net_qty,5)
        credit=self.bill((l,5),source=m)
        credit.action_post()
        c=self.c.with_user(self.users['manager'])
        c.action_reconcile()
        self.assertTrue(c.exception_ids.filtered(lambda x:not x.resolved))
        self.wiz('release',allocation_id=credit.boq_allocation_ids.id).action_confirm()
        c.action_reconcile()
        self.assertFalse(c.exception_ids.filtered(lambda x:not x.resolved))
        self.assertEqual(l.available_qty,10)

    def test_credit_requires_original(self):
        self.setup_contract()
        event = self.measure(10).line_ids.allocation_ids
        line = self.certify((event, 10)).line_ids
        wizard = self.wiz('credit', journal_id=self.journal.id, entry_ids=[entry(event, 2, line.id)])
        self.denied(wizard.action_preview)
        self.denied(wizard.action_confirm)
        self.assertFalse(line.billing_ids)
        self.assertEqual(line.available_qty, 10)

    def test_cancel_after_tax_remapping(self):
        self.setup_contract()
        event = self.measure(10).line_ids.allocation_ids
        line = self.certify((event, 10)).line_ids
        move = self.bill((line, 4))
        tax = self.env['account.tax'].create(dict(name='New BOQ sales tax', type_tax_use='sale',
            amount_type='percent', amount=7, price_include_override='tax_excluded'))
        self.product.taxes_id = tax
        self.denied(move.action_post)
        self.assertEqual((move.state, line.reserved_qty), ('draft', 4))
        move.button_cancel()
        self.assertEqual((line.reserved_qty, line.available_qty, line.available_amount), (0, 10, line.amount))
        replacement = self.bill((line, 4))
        self.assertEqual(replacement.invoice_line_ids.tax_ids, tax)

    def test_tax_and_mapping(self):
        self.setup_contract(10,100)
        l=self.certify((self.measure(10).line_ids.allocation_ids,10)).line_ids
        income=self.product.product_tmpl_id.get_product_accounts()['income']
        dest=self.env['account.account'].create(dict(name='Mapped construction',code='978654',account_type='income'))
        fp=self.env['account.fiscal.position'].create(dict(name='BOQ mapping',account_ids=[
            Command.create(dict(account_src_id=income.id,account_dest_id=dest.id))]))
        self.partner.property_account_position_id=fp
        tax=self.env['account.tax'].create(dict(name='P4 10%',type_tax_use='sale',amount=10,amount_type='percent',
                                              price_include_override='tax_excluded'))
        self.product.taxes_id=tax
        m=self.bill((l,3))
        self.assertEqual(m.invoice_line_ids.account_id,dest)
        self.assertEqual((m.amount_untaxed,m.amount_tax,m.amount_total),(300,30,330))
        m.action_post()
        self.assertFalse(self.company.currency_id.round(sum(m.line_ids.mapped('balance'))))
        self.product.taxes_id=tax.copy(dict(name='P4 incl',price_include_override='tax_included'))
        before=self.env['account.move'].search_count([])
        self.denied(lambda:self.bill((l,1)))
        self.assertEqual(before,self.env['account.move'].search_count([]))
        self.assertEqual(l.available_qty,7)
        self.denied(self.wiz('invoice',entry_ids=[entry(l.allocation_event_id,1,l.id)]).action_confirm)

    def test_finance_failure_boundaries(self):
        self.setup_contract(10, 100)
        event = self.measure(10).line_ids.allocation_ids
        cert = self.prepare((event, 10))
        cert.action_submit()
        approval = self.wiz('approved', certificate_id=cert.id)
        with patch.object(type(self.c), '_audit_finance', side_effect=RuntimeError('audit unavailable')):
            with self.assertRaisesRegex(RuntimeError, 'audit unavailable'):
                approval.action_confirm()
        self.assertEqual(cert.state, 'submitted')
        self.assertEqual(event.certifiable, 10)
        approval.action_confirm()
        moves = self.env['account.move']
        line = cert.line_ids
        invoice = None
        for amount in (4, 2):
            count = moves.search_count([])
            with patch.object(type(moves), '_boq_event', side_effect=RuntimeError('event failed')):
                with self.assertRaisesRegex(RuntimeError, 'event failed'):
                    self.bill((line, amount), source=invoice)
            self.assertEqual(moves.search_count([]), count)
            self.assertEqual(line.available_qty, 6 if invoice else 10)
            document = self.bill((line, amount), source=invoice)
            with patch.object(type(moves), '_boq_event', side_effect=RuntimeError('event failed')):
                with self.assertRaisesRegex(RuntimeError, 'event failed'):
                    document.action_post()
            self.assertEqual(document.state, 'draft')
            self.assertEqual(self.c.held_amount, 0)
            document.action_post()
            if not invoice:
                invoice = document
        self.balances(1000, 400, 200, 200, 0, 200, 600)
        release = self.wiz('release', allocation_id=document.boq_allocation_ids.id)
        with patch.object(type(cert), '_remind', side_effect=RuntimeError('reminder failed')):
            with self.assertRaisesRegex(RuntimeError, 'reminder failed'):
                release.action_confirm()
        self.balances(1000, 400, 200, 200, 0, 200, 600)
        release.action_confirm()
        self.balances(1000, 400, 200, 200, 0, 0, 800)

    def test_payment_and_unrelated_invoice(self):
        self.setup_contract(10, 100)
        self.product.taxes_id = False
        line = self.certify((self.measure(10).line_ids.allocation_ids, 10)).line_ids
        term = self.env.ref('account.account_payment_term_30days')
        request = self.wiz('invoice', journal_id=self.journal.id, term_id=term.id,
                           entry_ids=[entry(line.allocation_event_id, 4, line.id)])
        move = self.env['account.move'].browse(request.action_confirm()['res_id'])
        self.assertEqual(move.invoice_payment_term_id, term)
        self.assertEqual((move.invoice_date_due - move.invoice_date).days, 30)
        accountant = new_test_user(self.env, login='gt097_accounting_only',
            groups='base.group_user,account.group_account_invoice',
            context={'no_reset_password': True})
        self.denied(move.with_user(accountant).action_post)
        self.assertEqual(move.state, 'draft')
        move.with_user(self.users['billing']).action_post()
        self.assertEqual(move.amount_residual, 400)
        bank = self.env['account.journal'].search([
            ('type', '=', 'bank'), ('company_id', '=', self.company.id)], limit=1)
        self.assertTrue(bank)
        method = bank.inbound_payment_method_line_ids[:1]
        method.payment_account_id = bank.default_account_id
        register = self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=move.ids).create({
                'journal_id': bank.id, 'payment_method_line_id': method.id})
        payment = register._create_payments()
        self.assertEqual(payment.amount, 400)
        self.assertEqual(move.amount_residual, 0)
        self.assertTrue(move.line_ids.filtered(
            lambda l: l.account_id.account_type == 'asset_receivable').reconciled)
        ordinary = self.env['account.move'].create({
            'move_type': 'out_invoice', 'partner_id': self.partner.id,
            'journal_id': self.journal.id, 'invoice_date': move.invoice_date,
            'invoice_line_ids': [Command.create({
                'product_id': self.product.id, 'quantity': 1, 'price_unit': 30})]})
        ordinary.invoice_line_ids.quantity = 2
        ordinary.with_user(accountant).action_post()
        self.assertEqual(ordinary.amount_untaxed, 60)
        self.assertFalse(ordinary.boq_allocation_ids)
        self.balances(1000, 400, 0, 400, 0, 0, 600)

    def test_views(self):
        self.setup_contract()
        e=self.measure(1).line_ids.allocation_ids
        for name,user in self.users.items():
            menus=self.env['ir.ui.menu'].with_user(user)._visible_menu_ids()
            self.assertIn(self.env.ref(P+'menu_fin_all').id,menus)
            self.assertEqual(self.env.ref(P+'menu_fin_invoice').id in menus,name=='billing')
            self.assertEqual(self.env.ref(P+'menu_fin_certify').id in menus,name in ('admin','surveyor'))
            for model in ('certificate','certificate.line','billing.allocation','billing.exception'):
                obj=self.model(model,name)
                for kind in ('list','form','search'):
                    self.assertTrue(obj.get_view(view_type=kind)['arch'])
            arch=self.model('certificate',name).get_view(view_type='form')['arch']
            self.assertEqual('Generate Customer Invoice' in arch,name=='billing')
            self.assertEqual(self.model('certificate',name).fields_get()['amount']['currency_field'],'currency_id')
        w=self.model('finance.wizard')
        self.assertIn('contract_id',w.fields_get()['segment_id']['domain'])
        self.assertTrue(w.fields_get()['date']['required'])
        with Form(w.with_context(default_operation='certify',default_contract_id=self.c.id)) as f:
            f.evidence='Site records'
            f.period_start=e.source_id.measurement_date
            f.period_end=e.source_id.measurement_date
        wiz=f.save()
        wiz.action_load()
        self.assertEqual(wiz.entry_ids.event_id,e)
        self.assertEqual(wiz.entry_ids.quantity,0)
        wiz.entry_ids.quantity=1
        self.assertEqual(wiz.entry_ids.estimate,6500)
        wiz.confirmed=True
        cert=self.model('certificate').browse(wiz.action_confirm()['res_id'])
        cert.action_submit()
        self.wiz('approved',certificate_id=cert.id).action_confirm()
        inv=self.bill((cert.line_ids,1))
        self.assertEqual(inv.action_boq_sources()['domain'],[('id','in',cert.ids)])
        self.denied(inv.with_user(self.outsider).action_boq_sources)
        self.assertIn('boq_allocation_ids',inv.get_view(view_type='form')['arch'])
        self.assertEqual(self.model('certificate.line').search_count([('id','=',cert.line_ids.id),('status','=','pending')]),1)
        inv.action_post()
        self.assertEqual(cert.line_ids.status,'billed')
        detail=self.c.action_breakdown()
        self.assertEqual(detail['views'][0][0],self.env.ref(P+'p4_breakdown').id)
        self.assertIn(cert.name,self.c.financial_breakdown)
        self.assertIn('Rate tranche',self.c.financial_breakdown)
        self.assertEqual(self.c.financial_breakdown.count('<table'),4)

    def test_sale_order(self):
        self.users['surveyor'].group_ids += self.env.ref('sales_team.group_sale_salesman')
        self.users['manager'].group_ids += self.env.ref('sales_team.group_sale_manager')
        def order():
            o=self.env['sale.order'].create(dict(partner_id=self.partner.id,user_id=self.users['surveyor'].id,
                order_line=[Command.create(dict(product_id=self.product.id,product_uom_qty=5,price_unit=100))]))
            o.action_confirm()
            return o
        self.product.invoice_policy='order'
        dedicated=order()
        self.setup_contract(sale_order_id=dedicated.id,currency_id=dedicated.currency_id.id)
        l=self.certify((self.measure(10).line_ids.allocation_ids,10)).line_ids
        self.denied(lambda:self.bill((l,5)))
        self.c.with_user(self.users['manager']).action_dedicate()
        self.denied(dedicated._create_invoices)
        self.denied(dedicated.order_line._prepare_invoice_line)
        controlled=self.bill((l,5))
        ordinary=order()
        self.denied(lambda:ordinary.order_line.write({
            'invoice_lines':[Command.link(controlled.invoice_line_ids.id)]}))
        inv=ordinary._create_invoices()
        self.assertFalse(inv.boq_contract_id)
        self.denied(lambda:inv.invoice_line_ids.write({'sale_line_ids':[Command.link(dedicated.order_line.id)]}))
        self.denied(lambda:dedicated.order_line.write({'invoice_lines':[Command.link(inv.invoice_line_ids.id)]}))
        inv.action_post()
        self.assertEqual(inv.state,'posted')
        self.setup_contract(sale_order_id=ordinary.id,currency_id=ordinary.currency_id.id)
        self.denied(self.c.with_user(self.users['manager']).action_dedicate)
        inv.button_draft()
        inv.button_cancel()

    def test_two_company_billing(self):
        def cycle(rate):
            self.setup_contract(10, rate)
            sheet = self.measurement(self.c, self.i, 8)
            attachment = self.env['ir.attachment'].with_user(self.users['engineer']).create(
                dict(res_model=sheet._name, res_id=sheet.id, name='Site.txt', raw=b'Site record'))
            self.approve_measurement(sheet)
            change = self.accept(q=1, rate=rate)
            cert = self.certify((sheet.line_ids.allocation_ids, 8))
            invoice = self.bill((cert.line_ids, 6))
            invoice.action_post()
            refund = self.bill((cert.line_ids, 1), source=invoice)
            refund.action_post()
            self.balances(8*rate, 6*rate, rate, 5*rate, 0, rate, 2*rate)
            rule = self.model('reminder','admin').create(dict(category='Verification', days=0))
            self.assertEqual(invoice.company_id, self.env.company)
            self.assertEqual(refund.journal_id, self.journal)
            return self.c, change, sheet, cert, invoice, refund, rule, attachment

        first = cycle(100)
        client = self.client
        original = self.env
        self.addCleanup(setattr, self, 'env', original)
        for user in self.users.values():
            user.company_ids += self.company2
        self.env = original(context=dict(original.context, allowed_company_ids=self.company2.ids))
        self.journal = setup_chart(self.env)
        self.env.company.email = 'other-site@example.invalid'
        self.partner = self.env['res.partner'].create(dict(name='Eastbank', is_company=True))
        self.project = self.env['project.project'].create(dict(name='Eastbank Wharf',
            company_id=self.company2.id, partner_id=self.partner.id, privacy_visibility='employees'))
        self.client = test_phase3.portal_user(self.env, self.partner, 'gt097_eastbank', self.company2)
        self.product = self.env['product.product'].create(dict(name='Eastbank service',
            type='service', sale_ok=True, uom_id=self.unit.id))
        second = cycle(200)
        for local, remote, company, contact in (
                (first, second, self.company, client), (second, first, self.company2, self.client)):
            env = original(user=self.users['admin'], context={'allowed_company_ids': company.ids})
            for own, other in zip(local[:4], remote[:4]):
                model = env[own._name]
                self.assertEqual(model.search([('id', 'in', [own.id, other.id])]).ids, own.ids)
                self.denied(lambda: other.with_env(env).read())
            self.denied(lambda: remote[6].with_env(env).read())
            self.denied(lambda: remote[7].with_env(env).read(['raw']))
            for move in remote[4:6]:
                self.denied(lambda: move.with_env(env(user=self.users['billing'])).read())
            self.denied(lambda: env['gt.boq.contract'].control_center({'id':str(remote[0].id)}))
            portal = env(user=contact)['gt.boq.variation']
            self.assertFalse(portal._portal_records(remote[1].id))
            self.assertEqual(portal._portal_records(local[1].id).ids, local[1].ids)

    def test_whole_currency_and_lock_date(self):
        whole = self.env['res.currency'].create(dict(name='Z97', symbol='Z', rounding=1))
        self.setup_contract(3, 101, currency_id=whole.id)
        self.product.taxes_id = False
        event = self.measure(3).line_ids.allocation_ids
        line = self.certify((event, 3)).line_ids
        self.company.sale_lock_date = '2026-07-01'
        invoice = self.bill((line, 3))
        invoice.action_post()
        self.assertGreater(invoice.date, self.company.sale_lock_date)
        self.assertEqual(invoice.amount_untaxed, 303)
        self.assertTrue(self.company.currency_id.is_zero(sum(invoice.line_ids.mapped('balance'))))
        refunds = []
        for qty in (0.5, 0.5, 2):
            credit = self.bill((line, qty), source=invoice)
            credit.action_post()
            self.assertGreater(credit.date, self.company.sale_lock_date)
            refunds.append(credit.amount_untaxed)
            self.assertEqual(self.c.available_amount, 0)
        self.assertEqual(sum(refunds), 303)
        self.balances(303, 303, 303, 0, 0, 303, 0)
        self.denied(lambda: self.bill((line, 1), source=invoice))

    def test_currency(self):
        self.setup_contract(3,10.01,currency_id=self.currency.id)
        e=self.measure(3).line_ids.allocation_ids
        l=self.certify((e,.25)).line_ids
        self.assertEqual(l.amount,2.503)
        m=self.bill((l,.25))
        m.action_post()
        self.assertEqual(m.currency_id,self.currency)
        self.assertEqual(m.amount_untaxed,2.503)
        credit=self.bill((l,.25),source=m)
        credit.action_post()
        self.assertEqual(self.c.net_amount,0)
        self.assertEqual(self.c.held_amount,l.amount)

    def test_source_security(self):
        self.setup_contract(5,0)
        e=self.measure(5).line_ids.allocation_ids
        l=self.certify((e,2)).line_ids
        self.assertEqual(l.amount,0)
        self.assertEqual(l.available_qty,2)
        old=self.c
        self.setup_contract(10,5)
        self.denied(lambda:self.prepare((e,1)))
        self.denied(lambda:self.bill((l,1)))
        self.c=self.contract()
        self.denied(self.wiz('certify').action_confirm)
        self.c=old
        u=self.users['viewer']
        u.sudo().write({'company_ids':[Command.set(self.company2.ids)],'company_id':self.company2.id})
        for rec in (l,l.certificate_id,l.certificate_id.history_ids):
            self.assert_company_isolated(rec,u)
        self.users['billing'].group_ids -= self.env.ref('account.group_account_invoice')
        self.denied(lambda:self.bill((l,1)))

    def test_integrity_rollback(self):
        self.setup_contract()
        e=self.measure(100).line_ids.allocation_ids
        l=self.certify((e,70)).line_ids
        self.approve_measurement(self.correction(e.source_id,20))
        self.assertEqual(e.certifiable,10)
        self.denied(lambda:self.approve_measurement(self.correction(e.source_id,11)))
        m=self.bill((l,40))
        self.env.flush_all()
        self.cr.execute("UPDATE account_move_line SET quantity=41 WHERE id=%s",[m.invoice_line_ids.id])
        self.env.invalidate_all()
        self.denied(m.action_post)
        self.assertEqual((m.state,l.reserved_qty),('draft',40))
        c=self.c.with_user(self.users['manager'])
        c.action_reconcile()
        self.assertEqual(c.exception_ids.move_id,m)
        self.assertFalse(c.exception_ids.resolved)

    def test_three_part_rounding(self):
        self.env['decimal.precision'].search([('name','=','Product Unit')]).write({'digits':3})
        self.setup_contract(1,10.01)
        event=self.measure(1).line_ids.allocation_ids
        values=[self.certify((event,q)).amount for q in (.333,.333,.334)]
        self.assertEqual(self.c.certified_amount,10.01)
        self.assertEqual(event.certifiable,0)
        _logger.info('P4 cumulative 0.333 + 0.333 + 0.334: %s',values)

    def test_held_correction(self):
        self.setup_contract(3,50)
        event=self.measure(3).line_ids.allocation_ids
        cert=self.certify((event,3))
        result=self.wiz('reverse',segment_id=cert.line_ids.id).action_confirm()
        r=self.model('certificate','manager').browse(result['res_id'])
        r.action_submit()
        self.wiz('approved','admin',certificate_id=r.id).action_confirm()
        self.assertEqual(event.held,3)
        self.approve_measurement(self.correction(event.source_id,3))
        self.assertEqual((event.net_allocated,event.certifiable,event.held),(0,0,0))
        self.assertFalse(r.line_ids.on_hold)

    def test_rejection_and_return(self):
        self.setup_contract()
        e=self.measure(1).line_ids.allocation_ids
        cert=self.prepare((e,1))
        cert.action_submit()
        self.denied(self.wiz('rejected',evidence=False,certificate_id=cert.id).action_confirm)
        self.wiz('rejected',certificate_id=cert.id).action_confirm()
        self.assertEqual(cert.state,'rejected')
        draft=self.prepare((e,1))
        draft.action_cancel()
        self.assertEqual(draft.state,'cancelled')
        self.assertEqual(e.certifiable,1)

    def test_variation_protection(self):
        self.setup_contract(100,10)
        e=self.measure(70).line_ids.allocation_ids
        l=self.certify((e,60)).line_ids
        m=self.bill((l,50))
        t=self.w.tranche_ids
        self.denied(self.draft('decrease',31,0,[(t,31)]).action_submit)
        self.accept('rate',30,20,[(t,30)])
        self.assertEqual((self.c.revised_amount,l.rate,m.invoice_line_ids.price_unit),(1300,10,10))
        m.action_post()
        self.assertEqual(m.amount_untaxed,500)

    def test_import_rpc(self):
        from odoo.service.model import call_kw
        self.setup_contract()
        cert=self.certify((self.measure(10).line_ids.allocation_ids,10))
        self.denied(lambda:call_kw(cert,'write',[cert.ids,{'state':'draft'}],{}))
        self.denied(lambda:call_kw(cert.line_ids,'unlink',[cert.line_ids.ids],{}))
        self.denied(lambda:call_kw(cert,'create',[[dict(state='approved')]],{}))
        obj=self.model('certificate')
        self.assertFalse(obj.has_access('create'))
        from odoo.exceptions import AccessError
        try:
            result=obj.load(['name','state'],[['Imported','approved']])
        except AccessError:
            pass
        else:
            self.assertFalse(result['ids'])
            self.assertTrue(result['messages'])
        self.denied(lambda:obj.check_access('create'))
        result=obj.with_user(self.outsider).search_read([('id','=',cert.id)],['name'])
        self.assertFalse(result)
        self.assertFalse(obj.with_user(self.outsider)._read_group([('id','=',cert.id)],['state'],['__count']))
        self.denied(lambda:cert.with_user(self.outsider).export_data(['name','approval_snapshot']))
        self.assertEqual(cert.state,'approved')





@tagged('post_install','-at_install')
class TestFinanceConcurrency(test_measurement_concurrency.TransactionCase):
    independent_cursor = test_measurement_concurrency.TestMeasurementConcurrency.independent_cursor
    environments = test_measurement_concurrency.TestMeasurementConcurrency.environments

    def test_dedication_race(self):
        uid,cid,iid,_=test_concurrency.TestIndependentTransactions.fixture(self)
        with self.independent_cursor() as cr:
            env=api.Environment(cr,uid,{})
            setup_chart(env(su=True))
            env.user.sudo().write({'group_ids':[Command.link(env.ref('sales_team.group_sale_manager').id),
                                               Command.link(env.ref('account.group_account_invoice').id)]})
            c=env['gt.boq.contract'].browse(cid)
            product=env['gt.boq.item'].browse(iid).product_id
            product.sudo().invoice_policy='order'
            sale=env['sale.order'].create(dict(partner_id=c.partner_id.id,order_line=[Command.create(
                dict(product_id=product.id,product_uom_qty=1,price_unit=10))]))
            sale.action_confirm()
            oid=sale.id
            c.sale_order_id=oid
            c.action_submit()
            c.write(dict(approval_reference='Dedicated',approval_notes='Exclusive contract order'))
            c.action_approve()
            cr.commit()
        with self.independent_cursor() as a,self.independent_cursor() as b:
            ea,eb=self.environments(a,b,uid)
            order=eb['sale.order'].browse(oid)
            ea['gt.boq.contract'].browse(cid).action_dedicate()
            with self.assertRaises(LockError):
                order._create_invoices()
            b.rollback()
            a.commit()
            eb.invalidate_all()
            with self.assertRaises(UserError):
                order._create_invoices()
            self.assertFalse(order.invoice_ids)
            b.rollback()

    def test_financial_transactions(self):
        uid,cid,_,mid,_=test_measurement_concurrency.TestMeasurementConcurrency.fixture(self)
        with self.independent_cursor() as cr:
            env=api.Environment(cr,uid,{})
            c=env['gt.boq.contract'].browse(cid)
            journal=setup_chart(env(su=True)).id
            env.user.sudo().write({'group_ids':[Command.link(env.ref(P+'group_billing').id),
                                               Command.link(env.ref('account.group_account_invoice').id)]})
            preparer=env['gt.boq.measurement'].browse(mid).prepared_by_id
            preparer.sudo().write({'group_ids':[Command.link(env.ref(P+'group_surveyor').id)]})
            e=c.work_item_ids.event_ids.filtered('allocated')
            certs=[]
            for n in range(2):
                wiz=wizard(env(user=preparer),c,'certify',reference=f'Race {n}',entry_ids=[entry(e,400)])
                cert=wiz.env['gt.boq.certificate'].browse(wiz.action_confirm()['res_id'])
                cert.action_submit()
                certs.append(cert.id)
            cr.commit()
        with self.independent_cursor() as a,self.independent_cursor() as b:
            ea,eb=self.environments(a,b,uid)
            b.execute("SET lock_timeout = '3s'")
            def race(fn):
                result=fn(ea)
                with self.assertRaises(LockError):
                    fn(eb)
                b.rollback()
                a.commit()
                eb.invalidate_all()
                with self.assertRaises(UserError):
                    fn(eb)
                b.rollback()
                eb.invalidate_all()
                return result
            def contract(env):
                return env['gt.boq.contract'].browse(cid)
            def compete(make):
                # Persist both requests before taking the contract lock. Otherwise
                # the second wizard insert waits on the FK before reaching the action.
                requests=[make(n) for n in (0,1)]
                a.commit()
                b.rollback()
                eb.invalidate_all()
                return race(lambda env:requests[int(env is eb)].with_env(env).action_confirm())
            compete(lambda n:wizard(ea,contract(ea),'approved',certificate_id=certs[n]))
            def generate(source=False):
                l=ea['gt.boq.certificate'].browse(certs[0]).line_ids
                original=ea['account.move'].browse(source)
                return compete(lambda n:wizard(ea,contract(ea),'credit' if source else 'invoice',journal_id=journal,
                    original_id=source,entry_ids=[entry(l.allocation_event_id,400,l.id,original.boq_allocation_ids.id)]))['res_id']
            inv=generate()
            race(lambda env:env['account.move'].browse(inv).action_post() if env is ea else
                 env['account.move'].browse(inv).button_cancel())
            credit=generate(inv)
            race(lambda env:env['account.move'].browse(credit).action_post() if env is ea else
                 env['account.move'].browse(credit).button_cancel())
            compete(lambda n:wizard(ea,contract(ea),'release',
                 allocation_id=ea['account.move'].browse(credit).boq_allocation_ids.id))
            self.assertEqual(contract(ea).available_amount,4000)
            # A second manager prepares the reversal. Two independent approval
            # requests must produce only one reversal and one physical hold.
            author = ea['res.users'].browse(preparer.id)
            author.sudo().write({'group_ids': [Command.link(ea.ref(P+'group_manager').id)]})
            segment = ea['gt.boq.certificate'].browse(certs[0]).line_ids
            request = wizard(ea(user=author), contract(ea), 'reverse', segment_id=segment.id)
            reversal = request.env['gt.boq.certificate'].browse(request.action_confirm()['res_id'])
            reversal.action_submit()
            compete(lambda n: wizard(ea, contract(ea), 'approved', certificate_id=reversal.id))
            self.assertEqual(contract(ea).available_amount, 0)
            self.assertEqual(segment.allocation_event_id.held, 400)
            a.rollback()


