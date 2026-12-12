# Copyright 2026 Golok Technology. License OPL-1.
import logging
import time
from odoo import Command, api
from odoo.exceptions import LockError, UserError
from odoo.tests import tagged, Form
from .test_phase3 import VariationCase
from . import test_measurement_concurrency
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
        self.balances(3065000,1300000,130000,1170000,0,1895000)
        self.denied(lambda:self.bill((l,171)))
        self.denied(lambda:self.approve_measurement(self.correction(m.line_ids,1)))
        self.approve_measurement(self.correction(n.line_ids,10))
        self.assertEqual((self.w.measured_quantity,self.c.original_amount,self.c.revised_amount),(520,3250000,3610000))
        self.assertEqual((first.approval_snapshot,inv.state,credit.state),(before,'posted','posted'))
        self.assertEqual(second.line_ids.mapped('rate'),[6500,7000])
        both = self.bill((l,1),*( (x,x.quantity) for x in second.line_ids))
        self.assertEqual(both.amount_untaxed,796500)
        self.assertEqual(len(both.boq_allocation_ids),3)
