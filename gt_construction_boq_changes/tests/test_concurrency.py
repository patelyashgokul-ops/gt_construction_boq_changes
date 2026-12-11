"""Real independent-cursor integration tests; commits are confined to this test DB.

Fixtures are deliberately committed here so other PostgreSQL transactions can see
and contend for them. Normal application operations never commit transactions.
"""
import uuid
import json
from psycopg2 import errors
from odoo import api, Command, SUPERUSER_ID, sql_db
from odoo.exceptions import UserError
from odoo.tests import TransactionCase, tagged, new_test_user
from odoo.tools import mute_logger
from odoo.exceptions import LockError


@tagged('post_install', '-at_install')
class TestIndependentTransactions(TransactionCase):
    def independent_cursor(self):
        # registry.cursor is patched to a shared TestCursor by TransactionCase.
        return sql_db.db_connect(self.cr.dbname).cursor()

    def fixture(self):
        with self.independent_cursor() as cr:
            env=api.Environment(cr,SUPERUSER_ID,{})
            token=uuid.uuid4().hex[:10]
            user=new_test_user(env,context={'no_reset_password':True},login='gt097_race_'+token,
                groups='base.group_user,project.group_project_user,gt_construction_boq_changes.group_admin',
                company_id=env.company.id,company_ids=[Command.set([env.company.id])])
            partner=env['res.partner'].create({'name':'Race customer '+token})
            project=env['project.project'].create({'name':'Race project '+token,'partner_id':partner.id,
                'company_id':env.company.id,'privacy_visibility':'employees'})
            product=env['product.product'].create({'name':'Race service '+token,'type':'service','sale_ok':True,
                'uom_id':env.ref('uom.product_uom_unit').id})
            vals={'name':'Race contract '+token,'partner_id':partner.id,'project_id':project.id,
                'contract_date':'2026-01-01','start_date':'2026-01-02','expected_end_date':'2026-12-31'}
            contract=env['gt.boq.contract'].with_user(user).create(vals)
            other=env['gt.boq.contract'].with_user(user).create(vals)
            section=env['gt.boq.section'].with_user(user).create({'contract_id':contract.id,'name':'Structure','code':'S'})
            item=env['gt.boq.item'].with_user(user).create({'contract_id':contract.id,'section_id':section.id,
                'name':'Work','code':'I','product_id':product.id,'uom_id':product.uom_id.id,'quantity':1,'unit_rate':10})
            cr.commit()
            return user.id,contract.id,item.id,other.id

    def test_t32_approval_item_serialization(self):
        uid,cid,iid,_=self.fixture()
        with self.independent_cursor() as a, self.independent_cursor() as b:
            a.execute('SELECT pg_backend_pid()'); pid_a=a.fetchone()[0]
            b.execute('SELECT pg_backend_pid()'); self.assertNotEqual(pid_a,b.fetchone()[0])
            ea,eb=api.Environment(a,uid,{}),api.Environment(b,uid,{})
            ca=ea['gt.boq.contract'].browse(cid)
            ib=eb['gt.boq.item'].browse(iid)
            self.assertEqual(ib.quantity,1)
            # A real second transaction must fail before it can alter the baseline.
            ca._lock()
            with self.assertRaises(LockError):
                ib.write({'quantity':2})
            b.rollback()
            ea['gt.boq.item'].browse(iid).write({'quantity':3})
            ca.action_submit()
            ca.write({'approval_reference':'Race approval','approval_notes':'Serialized baseline'})
            ca.action_approve()
            a.commit()
            eb.invalidate_all()
            with self.assertRaises(UserError):
                ib.write({'quantity':2})
            b.rollback()
            self.assertEqual(eb['gt.boq.item'].browse(iid).quantity,3)

        # Zero-value edits must also update the parent row. Otherwise a stale
        # REPEATABLE READ transaction could approve an old cached quantity even
        # though all monetary totals stayed zero.
        uid,cid,iid,_=self.fixture()
        with self.independent_cursor() as setup:
            es=api.Environment(setup,uid,{})
            es['gt.boq.item'].browse(iid).write({'unit_rate':0})
            setup.commit()
        with self.independent_cursor() as a, self.independent_cursor() as b:
            ea,eb=api.Environment(a,uid,{}),api.Environment(b,uid,{})
            ca=ea['gt.boq.contract'].browse(cid)
            self.assertEqual(ea['gt.boq.item'].browse(iid).quantity,1)
            eb['gt.boq.item'].browse(iid).write({'quantity':4})
            b.commit()
            with mute_logger('odoo.sql_db'),self.assertRaises(errors.SerializationFailure):
                ca.action_submit()
            a.rollback()
            ea.invalidate_all()
            ca.action_submit()
            ca.write({'approval_reference':'Zero amount','approval_notes':'Retried current data'})
            ca.action_approve()
            self.assertEqual(ea['gt.boq.item'].browse(iid).quantity,4)
            self.assertEqual(ca.original_amount,0)
            snapshot=ca.evidence_ids.filtered(lambda e:e.operation=='approval').snapshot
            self.assertEqual(json.loads(snapshot)['items'][0]['quantity'],4)
            a.commit()

    def test_t33_reference_uniqueness(self):
        uid,cid,_,other=self.fixture()
        with self.independent_cursor() as a, self.independent_cursor() as b:
            # B takes its transaction snapshot before A changes the reference.
            b.execute('SELECT reference FROM gt_boq_contract WHERE id=%s',(other,))
            a.execute('UPDATE gt_boq_contract SET reference=%s WHERE id=%s',('RACE/'+str(cid),cid))
            b.execute("SET LOCAL lock_timeout = '250ms'")
            with mute_logger('odoo.sql_db'),self.assertRaises(errors.LockNotAvailable):
                b.execute('UPDATE gt_boq_contract SET reference=%s WHERE id=%s',('RACE/'+str(cid),other))
            b.rollback()
            a.commit()
            with mute_logger('odoo.sql_db'),self.assertRaises(errors.UniqueViolation):
                b.execute('UPDATE gt_boq_contract SET reference=%s WHERE id=%s',('RACE/'+str(cid),other))
            b.rollback()

