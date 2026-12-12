# Copyright 2026 Golok Technology. License OPL-1.
"""Independent PostgreSQL transactions in the isolated integration database."""
import uuid

from odoo import api, Command
from odoo.exceptions import LockError, UserError
from odoo.tests import TransactionCase, tagged

from . import test_measurement_concurrency
from .common import P
from .test_phase3 import portal_user


@tagged('post_install', '-at_install')
class TestCommercialConcurrency(TransactionCase):
    independent_cursor = test_measurement_concurrency.TestMeasurementConcurrency.independent_cursor
    environments = test_measurement_concurrency.TestMeasurementConcurrency.environments

    def fixture(self):
        uid, cid, _, mid, _ = test_measurement_concurrency.TestMeasurementConcurrency.fixture(self)
        with self.independent_cursor() as cr:
            env = api.Environment(cr, uid, {})
            c = env['gt.boq.contract'].browse(cid)
            c.partner_id.sudo().is_company = True
            client = portal_user(env(su=True), c.partner_id, 'p3_race_' + uuid.uuid4().hex, c.company_id)
            grant = env['gt.boq.client'].create(dict(contract_id=cid, user_id=client.id))
            preparer = env['gt.boq.measurement'].browse(mid).prepared_by_id
            preparer.sudo().write({'group_ids': [Command.link(env.ref(P + 'group_surveyor').id)]})
            orders = []
            for rate in (20, 25):
                v = env['gt.boq.variation'].with_user(preparer).create(dict(contract_id=cid,
                    name='Parallel application', change_reason='Changed work', line_ids=[Command.create(dict(
                        change_type='increase', work_item_id=c.work_item_ids.id, proposed_quantity=100,
                        proposed_unit_rate=rate, justification='Design', evidence_reference='Drawing'))]))
                v.action_submit()
                v = v.with_user(uid)
                v.review_notes = 'Checked new terms'
                v.action_internal()
                v.action_send()
                orders.append(v.id)
            cr.commit()
            return uid, client.id, cid, mid, grant.id, orders

    def race(self, operation):
        uid, client, cid, mid, gid, (first, second) = self.fixture()
        with self.independent_cursor() as a, self.independent_cursor() as b:
            ea, eb = self.environments(a, b, uid)

            def decide(env, ident, decision='approve'):
                v = env['gt.boq.variation'].with_user(client).sudo().browse(ident)
                v._client_decide('1', v.proposal_digest, decision, 'yes', 'Decision on reviewed proposal')

            def contender():
                if operation == 'reject':
                    decide(eb, first, 'reject')
                else:
                    decide(eb, second if operation == 'conflict' else first)

            if operation == 'measurement':
                ea['gt.boq.measurement'].browse(mid).action_approve()
            elif operation == 'revoke':
                ea['gt.boq.client'].browse(gid).action_revoke()
            else:
                decide(ea, first)
            with self.assertRaises(LockError):
                contender()
            b.rollback()
            a.commit()
            eb.invalidate_all()
            with self.assertRaises(UserError):
                contender()
            b.rollback()
            eb.invalidate_all()
            contract = eb['gt.boq.contract'].browse(cid)
            self.assertEqual(contract.current_revision_id.revision_number, int(operation in ('reject', 'conflict')))
            self.assertEqual(contract.work_item_ids.measured_quantity, 480 if operation == 'measurement' else 400)
            contract.work_item_ids._reconcile()
            b.rollback()

    def test_t55_approve_reject(self):
        self.race('reject')

    def test_t56_measurement(self):
        self.race('measurement')

    def test_t57_revoke(self):
        self.race('revoke')

    def test_t58_conflict(self):
        self.race('conflict')
