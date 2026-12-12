# Copyright 2026 Golok Technology. License OPL-1.
import json
import logging
import time
from unittest.mock import patch

from lxml import etree, html
from odoo import Command, api
from odoo.exceptions import LockError, UserError, ValidationError
from odoo.tests import HttpCase, Form, tagged, new_test_user

from .common import P
from .test_phase2 import MeasurementCase

_logger = logging.getLogger(__name__)


def portal_user(env, partner, login, company):
    u = new_test_user(env, login=login, groups='base.group_portal', company_id=company.id,
                      context={'no_reset_password': True})
    u.partner_id.parent_id = partner.id
    return u


class VariationCase(MeasurementCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.partner.is_company = True
        cls.client = portal_user(cls.env, cls.partner, 'gt097_client', cls.company)
        cls.other = portal_user(cls.env, cls.partner, 'gt097_other', cls.company)
        cls.users['manager'].email = 'manager@example.invalid'
        cls.company.email = 'contracts@example.invalid'

    def setup_contract(self, quantity=500, rate=6500, unit=None, **vals):
        self.c = self.contract(**vals)
        if unit:
            self.product.uom_id = unit
        self.i = self.item(self.c, quantity=quantity, unit_rate=rate, uom_id=(unit or self.unit).id)
        self.approve(self.c)
        self.w = self.c.work_item_ids
        self.grant = self.model('client', 'manager').create(dict(contract_id=self.c.id, user_id=self.client.id))
        self.assertEqual(self.c.current_revision_id.revision_number, 0)

    def draft(self, kind='increase', q=50, rate=7000, cuts=(), role='surveyor', **vals):
        line = dict(change_type=kind, proposed_quantity=q, proposed_unit_rate=rate, work_item_id=self.w.id,
                    justification='Site instruction', evidence_reference='SI-01',
                    selection_ids=[Command.create(dict(tranche_id=t.id, quantity=x)) for t, x in cuts])
        if kind == 'new':
            line.update(work_item_id=False, proposed_item_code='B', proposed_item_name='Waterproofing',
                        proposed_description='Additional waterproofing', section_code='W', section_name='Protection',
                        product_id=self.product.id, uom_id=self.product.uom_id.id)
        line.update(vals)
        return self.model('variation', role).create(dict(name='Scope adjustment', change_reason='Approved design',
            contract_id=self.c.id, line_ids=[Command.create(line)]))

    def internal(self, v):
        v.action_submit()
        v = v.with_user(self.users['manager'])
        v.write({'review_notes': 'PRIVATE CHECK of quantities, evidence and rates'})
        v.action_internal()
        return v

    def send(self, v):
        v = self.internal(v)
        v.action_send()
        self.assertEqual(v.state, 'awaiting_client')
        self.assertIn(f'/my/construction-variations/{v.id}', v.sudo().mail_ids[-1].body_html)
        return v

    def decide(self, v, decision='approve', comment=''):
        target = self.env['gt.boq.variation'].with_user(self.client)._portal_records(v.id)
        target._client_decide(str(v.proposal_version), v.proposal_digest, decision, 'yes', comment)
        return v

    def accept(self, *args, **vals):
        return self.decide(self.send(self.draft(*args, **vals)))

    def measure(self, qty):
        return self.approve_measurement(self.measurement(self.c, self.i, qty))


@tagged('post_install', '-at_install')
class TestCommercial(VariationCase):
    def test_increase_partial_and_reversal(self):
        self.setup_contract()
        m = self.measure(530)
        self.assertEqual(self.w.excess_quantity, 30)
        self.accept(q=10, rate=6500)
        self.assertEqual(self.w.excess_quantity, 20)
        self.approve_measurement(self.correction(m.line_ids, 5))
        self.assertEqual((self.w.allocated_quantity, self.w.excess_quantity), (510, 15))
        self.accept(q=10)
        self.assertEqual(self.w.excess_quantity, 5)
        self.assertEqual(self.w.authorized_amount, 3385000)
        self.assertEqual(sum(m.line_ids.allocation_ids.mapped('allocated')), 520)


@tagged('post_install', '-at_install')
class TestPortal(VariationCase, HttpCase):
    def page(self, v):
        url = f'/my/construction-variations/{v.id}'
        response = self.url_open(url, timeout=60)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn('PRIVATE CHECK', response.text)
        doc = html.fromstring(response.content)
        data = {n.get('name'): n.get('value') for n in doc.xpath('//form[contains(@action,"/decision")]//input[@type="hidden"]')}
        self.assertIn('csrf_token', data)
        data.update(decision='approve', confirm='yes')
        return url, data

    def http_approve(self, v):
        url, data = self.page(v)
        response = self.url_open(url + '/decision', data=data, allow_redirects=False, timeout=60)
        self.assertEqual(response.status_code, 303)
        self.env.invalidate_all()
        self.assertEqual(v.state, 'approved')
        self.assertEqual(v.client_approver_id, self.client)

    def test_concrete_end_to_end(self):
        before = self.env['account.move'].search_count([])
        self.setup_contract(unit=self.env.ref('uom.product_uom_cubic_meter'))
        self.measure(350)
        m = self.measure(180)
        snapshot = m.approval_snapshot
        self.assertEqual((self.w.measured_quantity, self.w.allocated_quantity, self.w.excess_quantity), (530, 500, 30))
        v = self.send(self.draft())
        self.assertEqual((self.w.authorized_quantity, v.net_variation_amount), (500, 350000))
        self.authenticate(self.client.login, self.client.login)
        self.http_approve(v)
        self.assertEqual((self.w.authorized_quantity, self.w.remaining_quantity, self.w.excess_quantity), (550, 20, 0))
        self.assertEqual(self.w.authorized_amount, 3600000)
        t = self.w.tranche_ids[-1]
        self.assertEqual((t.rate, t.allocated), (7000, 30))
        self.http_approve(self.send(self.draft('rate', 20, 7500, [(t, 20)])))
        self.assertEqual(self.w.authorized_amount, 3610000)
        self.assertEqual(t.allocated, 30)
        later = self.measure(10)
        self.assertEqual(later.line_ids.allocation_ids.rate, 7500)
        self.assertEqual((self.w.measured_quantity, self.w.remaining_quantity), (540, 10))
        self.approve_measurement(self.correction(m.line_ids, 10))
        self.assertEqual(m.approval_snapshot, snapshot)
        self.assertEqual((self.w.measured_quantity, self.w.authorized_amount, t.available), (530, 3610000, 10))
        self.assertEqual(m.line_ids.allocation_ids[-1].reversed_id.rate, 7000)
        unit = self.env.ref('uom.product_uom_square_meter')
        product = self.product.copy({'uom_id': unit.id})
        new = self.send(self.draft('new', 100, 500, product_id=product.id, uom_id=unit.id))
        self.assertEqual(len(self.c.work_item_ids), 1)
        self.http_approve(new)
        self.assertEqual(self.c.current_revision_id.revision_number, 3)
        self.assertEqual(self.c.current_revision_id.revised_contract_amount, 3660000)
        self.assertEqual((self.c.original_amount, self.i.quantity, len(self.c.item_ids)), (3250000, 500, 1))
        self.assertEqual(self.c.original_amount + sum(self.c.revision_ids.mapped('approved_variation_amount')), 3660000)
        work = self.c.work_item_ids.filtered(lambda i: i.code == 'B')
        sheet = self.measurement(self.c, line_ids=[Command.create(dict(work_item_id=work.id, current_quantity=1))])
        self.approve_measurement(sheet)
        self.assertFalse(sheet.line_ids.boq_item_id)
        self.assertEqual(work.measured_quantity, 1)
        self.assertEqual(before, self.env['account.move'].search_count([]))
        self.assertNotIn('gt.boq.certificate', self.env.registry)
        _logger.info('P3 Concrete 3250000 + 350000 + 10000 + 50000 = 3660000 reconciled by HTTP')
