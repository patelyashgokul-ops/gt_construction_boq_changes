"""Committed fixtures only in isolated test DBs; genuine PostgreSQL cursors.

Normal business operations never commit. These tests deliberately do so to
exercise lock contention, REPEATABLE READ retries, stale reviews and uniqueness.
"""
from psycopg2 import errors
import uuid
from odoo import api, Command
from odoo.exceptions import LockError, UserError, ValidationError
from odoo.tests import TransactionCase, tagged, new_test_user
from odoo.tools import mute_logger

from . import test_concurrency


@tagged('post_install', '-at_install')
class TestMeasurementConcurrency(TransactionCase):
    independent_cursor = test_concurrency.TestIndependentTransactions.independent_cursor

    def fixture(self, correction=False, previous=400):
        uid, cid, iid, _ = test_concurrency.TestIndependentTransactions.fixture(self)
        with self.independent_cursor() as cr:
            env = api.Environment(cr, uid, {})
            c = env['gt.boq.contract'].browse(cid)
            i = env['gt.boq.item'].browse(iid)
            i.write({'quantity': 500})
            engineer = new_test_user(env(su=True), context={'no_reset_password': True},
                login='p2_race_engineer_%s_%s' % (cid, uuid.uuid4().hex[:12]),
                groups='base.group_user,project.group_project_user,gt_construction_boq_changes.group_engineer',
                company_id=c.company_id.id, company_ids=[Command.set(c.company_id.ids)])
            c.write({'assigned_user_ids': [Command.link(engineer.id)]})
            c.action_submit()
            c.write({'approval_reference': 'Race baseline', 'approval_notes': 'Original checked'})
            c.action_approve()

            def sheet(qty, source=None, approve=False):
                m = env['gt.boq.measurement'].with_user(engineer).create({'contract_id': cid,
                    'measurement_date': '2026-06-15', 'period_start': '2026-06-01', 'period_end': '2026-06-30',
                    'location_description': 'Race area', 'evidence_reference': 'Race evidence',
                    'measurement_type': 'correction' if source else 'standard',
                    'correction_reason': 'Remeasured' if source else False,
                    'line_ids': [Command.create({'boq_item_id': iid, 'current_quantity': qty,
                                                'correction_source_line_id': source.id if source else False})]})
                m.action_submit()
                m = m.with_user(uid)
                m.write({'review_notes': 'Race quantities reviewed'})
                m.action_verify()
                m.write({'approval_reference': 'Race approval', 'review_notes': 'Factual checked', 'excess_acknowledged': True})
                if approve:
                    m.action_approve()
                return m

            source = sheet(100 if correction else previous, approve=True)
            a = sheet(60 if correction else 80, source.line_ids if correction else None)
            b = sheet(60 if correction else 70, source.line_ids if correction else None)
            cr.commit()
            return uid, cid, iid, a.id, b.id

    def environments(self, a, b, uid):
        a.execute('SELECT pg_backend_pid()')
        pid = a.fetchone()[0]
        b.execute('SELECT pg_backend_pid()')
        self.assertNotEqual(pid, b.fetchone()[0])
        return api.Environment(a, uid, {}), api.Environment(b, uid, {})

    def test_p2_t40_competing_approvals(self):
        uid, cid, iid, aid, bid = self.fixture()
        with self.independent_cursor() as a, self.independent_cursor() as b:
            ea, eb = self.environments(a, b, uid)
            ma, mb = ea['gt.boq.measurement'].browse(aid), eb['gt.boq.measurement'].browse(bid)
            self.assertEqual(mb.line_ids.previous_approved_quantity, 400)
            ma.action_approve()
            with self.assertRaises(LockError):
                mb.action_approve()
            a.commit()
            with mute_logger('odoo.sql_db'), self.assertRaises(errors.SerializationFailure):
                mb.action_approve()
            b.rollback()
            eb.invalidate_all()
            with self.assertRaises(UserError):
                mb.action_approve()
            b.rollback()
            eb.invalidate_all()
            mb.write({'return_reason': 'Renew review after concurrent approval'})
            mb.action_return()
            mb.with_user(mb.prepared_by_id).action_submit()
            mb.write({'review_notes': 'Reviewed new previous quantity'})
            mb.action_verify()
            mb.write({'approval_reference': 'Retried approval', 'review_notes': 'Checked', 'excess_acknowledged': True})
            mb.action_approve()
            self.assertEqual(mb.line_ids.approved_previous_quantity_snapshot, 480)
            self.assertEqual(mb.line_ids.approved_excess_quantity_snapshot, 50)
            self.assertEqual(eb['gt.boq.item'].browse(iid).measured_quantity, 550)
            b.commit()

    def test_p2_t41_duplicate_approval(self):
        uid, cid, iid, aid, _ = self.fixture()
        with self.independent_cursor() as a, self.independent_cursor() as b:
            ea, eb = self.environments(a, b, uid)
            ma, mb = ea['gt.boq.measurement'].browse(aid), eb['gt.boq.measurement'].browse(aid)
            ma.action_approve()
            with self.assertRaises(LockError):
                mb.action_approve()
            b.rollback()
            a.commit()
            eb.invalidate_all()
            with self.assertRaises(UserError):
                mb.action_approve()
            b.rollback()
            eb.invalidate_all()
            self.assertEqual(eb['gt.boq.item'].browse(iid).measured_quantity, 480)
            self.assertEqual(eb['gt.boq.measurement'].browse(aid).approval_sequence, 2)

    def test_p2_t42_competing_corrections(self):
        uid, cid, iid, aid, bid = self.fixture(correction=True)
        with self.independent_cursor() as a, self.independent_cursor() as b:
            ea, eb = self.environments(a, b, uid)
            ma, mb = ea['gt.boq.measurement'].browse(aid), eb['gt.boq.measurement'].browse(bid)
            ma.action_approve()
            with self.assertRaises(LockError):
                mb.action_approve()
            b.rollback()
            a.commit()
            eb.invalidate_all()
            with self.assertRaises(ValidationError):
                mb.action_approve()
            b.rollback()
            eb.invalidate_all()
            self.assertEqual(eb['gt.boq.item'].browse(iid).measured_quantity, 40)
            self.assertEqual(eb['gt.boq.measurement'].browse(bid).state, 'verified')

    def test_concurrent_database_uniqueness(self):
        uid, cid, iid, aid, bid = self.fixture()
        for column in ('external_reference', 'reference'):
            with self.independent_cursor() as a, self.independent_cursor() as b:
                # Both rows belong to the same contract and company. SQL is
                # intentional here: prove DB protection independently of the ORM.
                a.execute('UPDATE gt_boq_measurement SET ' + column + '=%s WHERE id=%s', ('RACE/%s' % aid, aid))
                b.execute("SET LOCAL lock_timeout = '250ms'")
                with mute_logger('odoo.sql_db'), self.assertRaises(errors.LockNotAvailable):
                    b.execute('UPDATE gt_boq_measurement SET ' + column + '=%s WHERE id=%s', ('RACE/%s' % aid, bid))
                b.rollback()
                a.commit()
                with mute_logger('odoo.sql_db'), self.assertRaises(errors.UniqueViolation):
                    b.execute('UPDATE gt_boq_measurement SET ' + column + '=%s WHERE id=%s', ('RACE/%s' % aid, bid))
                b.rollback()
