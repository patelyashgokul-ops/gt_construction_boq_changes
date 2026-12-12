"""Phase 2 real ORM, authorization, evidence and native view contracts."""
import hashlib
import json
import logging
import time
from unittest.mock import patch

from lxml import etree
from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form, tagged

from .common import BoqCase, P

_logger = logging.getLogger(__name__)


class MeasurementCase(BoqCase):
    def active_contract(self, quantity=500):
        c = self.contract()
        i = self.item(c, quantity=quantity)
        self.approve(c)
        return c, i

    def measurement(self, c, i=None, quantity=10, **values):
        vals = {'contract_id': c.id, 'measurement_date': '2026-06-15', 'period_start': '2026-06-01',
                'period_end': '2026-06-30', 'location_description': 'North site, level 1',
                'evidence_reference': 'Engineer record 001'}
        if i:
            vals['line_ids'] = [Command.create({'boq_item_id': i.id, 'current_quantity': quantity})]
        vals.update(values)
        return self.model('measurement', 'engineer').create(vals)

    def verify_measurement(self, m):
        m.action_submit()
        reviewer = m.with_user(self.users['surveyor'])
        reviewer.write({'review_notes': 'Site evidence reviewed; actual quantities checked'})
        reviewer.action_verify()
        return reviewer

    def approve_measurement(self, m, verified=False):
        if not verified:
            self.verify_measurement(m)
        manager = m.with_user(self.users['manager'])
        manager.write({'approval_reference': 'Measurement approval', 'review_notes': 'Factual measurement checked',
                       'excess_acknowledged': True})
        manager.action_approve()
        return manager

    def correction(self, source, qty, **values):
        vals = {'measurement_type': 'correction', 'correction_reason': 'Rechecked site measurement',
                'line_ids': [Command.create({'boq_item_id': source.boq_item_id.id, 'current_quantity': qty,
                                            'correction_source_line_id': source.id})]}
        vals.update(values)
        return self.measurement(source.contract_id, **vals)

    def quantities(self, i, measured, excess, pending=0):
        i.invalidate_recordset()
        self.assertAlmostEqual(i.measured_quantity, measured)
        self.assertAlmostEqual(i.excess_quantity, excess)
        self.assertAlmostEqual(i.pending_quantity, pending)


@tagged('post_install', '-at_install')
class TestPhase2(MeasurementCase):
    def test_p2_t01_active_creation(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.assertEqual(m.company_id, c.company_id)
        self.assertEqual(m.line_ids.uom_id, i.uom_id)
        self.assertEqual(m.prepared_by_id, self.users['engineer'])

    def test_p2_t02_inactive_contract(self):
        c, i = self.ready()
        self.denied(lambda: self.measurement(c, i))
        c.action_cancel()
        self.denied(lambda: self.measurement(c, i))
        c, i = self.active_contract()
        # Archive through the existing authorized contract configuration path is
        # deliberately unavailable for active Phase 1 originals.
        self.denied(lambda: c.write({'active': False}))

    def test_p2_t03_references(self):
        c, i = self.active_contract()
        a, b = self.measurement(c, i), self.measurement(c, i)
        self.assertNotEqual(a.reference, b.reference)
        self.assertTrue(a.reference.startswith('MEAS/%s/' % c.company_id.id))
        self.denied(lambda: self.measurement(c, reference=a.reference))
        admin = self.users['admin']
        admin.company_ids += self.company2
        project = self.env['project.project'].create({'name': 'Reference company B',
            'company_id': self.company2.id, 'partner_id': self.partner.id, 'privacy_visibility': 'employees'})
        env = self.env['gt.boq.contract'].with_user(admin).with_company(self.company2).env
        d = env['gt.boq.contract'].create({'name': 'Second company contract', 'company_id': self.company2.id,
            'project_id': project.id, 'partner_id': self.partner.id, 'contract_date': '2026-01-01',
            'start_date': '2026-01-02', 'expected_end_date': '2026-12-31'})
        section = env['gt.boq.section'].create({'contract_id': d.id, 'code': 'B', 'name': 'Section'})
        env['gt.boq.item'].create({'contract_id': d.id, 'section_id': section.id, 'code': 'B', 'name': 'Work',
            'product_id': self.product.id, 'uom_id': self.unit.id, 'quantity': 500, 'unit_rate': 10})
        d.action_submit()
        d.write({'approval_reference': 'B', 'approval_notes': 'Approved company B baseline'})
        d.action_approve()
        m = env['gt.boq.measurement'].create({'contract_id': d.id, 'location_description': 'Company B site'})
        self.assertTrue(m.reference.startswith('MEAS/%s/' % self.company2.id))
        # DB uniqueness is scoped to company; cross-company identical references
        # are permissible even though normal sequences use distinct prefixes.
        self.cr.execute('UPDATE gt_boq_measurement SET reference=%s WHERE id=%s', (a.reference, m.id))

    def test_p2_t04_external_reference(self):
        c, i = self.active_contract()
        m = self.measurement(c, external_reference='  site-１ ')
        self.assertEqual(m.external_reference, 'SITE-1')
        self.denied(lambda: self.measurement(c, external_reference='SITE-1'))
        self.denied(lambda: self.model('measurement', 'engineer').with_context(default_external_reference=' site-1 ').create({
            'contract_id': c.id, 'location_description': 'Duplicate default reference'}))
        self.measurement(c)
        self.measurement(c)

    def test_p2_t05_cross_contract_item(self):
        c, i = self.active_contract()
        d, j = self.active_contract()
        self.denied(lambda: self.measurement(c, j))

    def test_p2_t06_cross_company_create(self):
        c, i = self.active_contract()
        self.users['engineer'].write({'company_ids': [Command.set([self.company2.id])], 'company_id': self.company2.id})
        self.denied(lambda: self.measurement(c, i))

    def test_p2_t07_periods(self):
        c, i = self.active_contract()
        for vals in ({'period_start': '2026-07-01'}, {'measurement_date': '2026-05-01'},
                     {'period_end': False}, {'measurement_date': False}):
            self.denied(lambda: self.measurement(c, i, **vals))

    def test_p2_t08_numeric(self):
        c, i = self.active_contract()
        for qty in (0, -1, float('nan'), float('inf'), -float('inf'), 1e308):
            self.denied(lambda: self.measurement(c, i, quantity=qty))
        m = self.measurement(c, i)
        for qty in (0, -1, float('nan'), float('inf')):
            self.denied(lambda: m.line_ids.write({'current_quantity': qty}))

    def test_p2_t09_uom_precision(self):
        c, i = self.active_contract()
        self.measurement(c, i, quantity=1.23)
        self.denied(lambda: self.measurement(c, i, quantity=1.234567))
        self.denied(lambda: self.measurement(c, line_ids=[Command.create({
            'boq_item_id': i.id, 'current_quantity': 1, 'uom_id': self.hour.id})]))

    def test_p2_t10_duplicates(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.denied(lambda: m.write({'line_ids': [Command.create({'boq_item_id': i.id, 'current_quantity': 1})]}))

    def test_p2_t11_previous(self):
        c, i = self.active_contract()
        self.approve_measurement(self.measurement(c, i, 350))
        m = self.measurement(c, i, 180)
        self.assertEqual(m.line_ids.previous_approved_quantity, 350)

    def test_p2_t12_cumulative(self):
        c, i = self.active_contract()
        self.approve_measurement(self.measurement(c, i, 350))
        self.assertEqual(self.measurement(c, i, 180).line_ids.projected_cumulative_quantity, 530)

    def test_p2_t13_remaining(self):
        c, i = self.active_contract()
        self.assertEqual(self.measurement(c, i, 350).line_ids.remaining_authorized_quantity, 150)

    def test_p2_t14_first_excess(self):
        c, i = self.active_contract()
        self.approve_measurement(self.measurement(c, i, 350))
        l = self.measurement(c, i, 180).line_ids
        self.assertEqual(l.excess_quantity, 30)
        self.assertEqual(l.incremental_excess_quantity, 30)
        self.assertEqual(l.remaining_authorized_quantity, 0)

    def test_p2_t15_incremental_excess(self):
        c, i = self.active_contract()
        self.approve_measurement(self.measurement(c, i, 530))
        l = self.measurement(c, i, 20).line_ids
        self.assertEqual(l.excess_quantity, 50)
        self.assertEqual(l.incremental_excess_quantity, 20)
        self.assertEqual(l.indicative_value, 0)

    def test_p2_t16_draft_excluded(self):
        c, i = self.active_contract()
        self.measurement(c, i, 350)
        self.quantities(i, 0, 0)

    def test_p2_t17_pending_excluded(self):
        c, i = self.active_contract()
        m = self.measurement(c, i, 530)
        m.action_submit()
        self.quantities(i, 0, 0, 530)
        reviewer = m.with_user(self.users['surveyor'])
        reviewer.write({'review_notes': 'Inspected'})
        reviewer.action_verify()
        self.quantities(i, 0, 0, 530)
        self.assertEqual(i.projected_excess_quantity, 30)

    def test_p2_t18_complete_workflow(self):
        cubic_meter = self.env.ref('uom.product_uom_cubic_meter')
        concrete = self.env['product.product'].create({
            'name': 'Concrete placement', 'type': 'service', 'uom_id': cubic_meter.id})
        c = self.contract()
        i = self.item(c, quantity=500, product_id=concrete.id, uom_id=cubic_meter.id)
        self.approve(c)
        original = c.original_amount
        baseline = c.evidence_ids.filtered(lambda e: e.operation == 'approval').snapshot
        invoices = self.env['account.move'].search_count([])
        a = self.approve_measurement(self.measurement(c, i, 350))
        b = self.approve_measurement(self.measurement(c, i, 180))
        self.quantities(i, 530, 30)
        snapshots = [a.approval_snapshot, b.approval_snapshot]
        adjustment = self.approve_measurement(self.correction(b.line_ids, 10))
        self.assertEqual((a | b | adjustment).line_ids.uom_id, cubic_meter)
        self.quantities(i, 520, 20)
        self.assertEqual(adjustment.line_ids.excess_reduction_quantity, 10)
        self.assertEqual(i.quantity, 500)
        self.assertEqual(c.original_amount, original)
        self.assertEqual(c.evidence_ids.filtered(lambda e: e.operation == 'approval').snapshot, baseline)
        self.assertEqual([a.approval_snapshot, b.approval_snapshot], snapshots)
        self.assertEqual(self.env['account.move'].search_count([]), invoices)
        self.assertEqual([a.approval_sequence, b.approval_sequence, adjustment.approval_sequence], [1, 2, 3])
        self.assertEqual(i.physical_progress, 104)

    def test_p2_t19_verify_authorization(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        m.action_submit()
        for who in ('engineer', 'manager', 'billing', 'viewer'):
            self.denied(lambda: m.with_user(self.users[who]).action_verify())

    def test_p2_t20_approval_authorization(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.verify_measurement(m)
        for who in ('engineer', 'surveyor', 'billing', 'viewer'):
            self.denied(lambda: m.with_user(self.users[who]).action_approve())

    def test_p2_t21_self_approval(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.verify_measurement(m)
        self.users['engineer'].group_ids += self.env.ref(P + 'group_manager')
        manager = m.with_user(self.users['engineer'])
        manager.write({'approval_reference': 'Self', 'review_notes': 'Self'})
        self.denied(manager.action_approve)

    def test_p2_t22_transitions(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.denied(lambda: m.with_user(self.users['surveyor']).action_verify())
        self.denied(lambda: m.with_user(self.users['manager']).action_approve())
        self.approve_measurement(m)
        self.denied(m.action_submit)
        self.denied(m.with_user(self.users['manager']).action_approve)
        self.denied(m.with_user(self.users['manager']).action_cancel)

    def test_p2_t23_reasons_recreate(self):
        c, i = self.active_contract()
        m = self.measurement(c, i, external_reference='EXT')
        m.action_submit()
        reviewer = m.with_user(self.users['surveyor'])
        self.denied(reviewer.action_return)
        self.denied(reviewer.action_reject)
        reviewer.write({'return_reason': 'Recheck location'})
        reviewer.action_return()
        self.assertTrue(m.audit_ids.filtered(lambda e: e.operation == 'measurement_submitted'))
        m.action_submit()
        reviewer.write({'rejection_reason': 'Duplicate physical work'})
        self.denied(reviewer.action_reject)
        reviewer.with_user(self.users['manager']).action_reject()
        clone = m.copy()
        self.assertEqual(clone.state, 'draft')
        self.assertNotEqual(clone.reference, m.reference)
        self.assertFalse(clone.external_reference)
        self.assertFalse(clone.audit_ids)
        self.assertFalse(clone.approval_snapshot)

    def test_p2_t24_excess_acknowledgement(self):
        c, i = self.active_contract()
        m = self.measurement(c, i, 530)
        self.verify_measurement(m)
        sheets = self.model('measurement')
        self.assertIn(m, sheets.search([('state', '=', 'verified'), ('has_excess_quantity', '=', True)]))
        self.assertNotIn(m, sheets.search([('has_excess_quantity', '=', False)]))
        manager = m.with_user(self.users['manager'])
        manager.write({'approval_reference': 'EXC', 'review_notes': 'Actual work'})
        self.denied(manager.action_approve)
        self.approve_measurement(m, verified=True)
        self.quantities(i, 530, 30)
        self.assertTrue(m.has_excess_quantity)
        self.assertIn(m, sheets.search([('state', '=', 'approved'), ('has_excess_quantity', '=', True)]))
        self.assertEqual(m.line_ids.current_quantity, 530)
        self.assertIn(i, self.model('item').search([('excess_quantity', '>', 0)]))
        self.assertIn(i, self.model('item').search([('latest_measurement_date', '=', '2026-06-15')]))
        self.assertNotIn(i, self.model('item').search([('latest_measurement_date', '>', '2026-06-15')]))

    def test_p2_t25_stale_verification(self):
        c, i = self.active_contract()
        a, b = self.measurement(c, i, 80), self.measurement(c, i, 70)
        self.verify_measurement(a)
        self.verify_measurement(b)
        self.approve_measurement(a, verified=True)
        self.denied(lambda: self.approve_measurement(b, verified=True))
        reviewer = b.with_user(self.users['surveyor'])
        reviewer.write({'return_reason': 'Renew quantity review'})
        reviewer.action_return()
        self.approve_measurement(b)
        self.quantities(i, 150, 0)

    def test_p2_t26_snapshot(self):
        c, i = self.active_contract()
        m = self.approve_measurement(self.measurement(c, i, 530))
        s = json.loads(m.approval_snapshot)
        self.assertEqual(s['version'], 1)
        self.assertEqual(s['lines'][0]['excess'], 30)
        self.assertEqual(s['lines'][0]['item_id'], i.id)
        self.assertEqual(s['lines'][0]['reference_rate'], i.unit_rate)
        self.assertEqual(s['approved_by'], self.users['manager'].id)
        self.assertEqual(s['approved_at'], str(m.approved_at))
        self.assertEqual(m.approval_snapshot, json.dumps(s, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False))
        for event in m.audit_ids:
            self.assertEqual(event.digest, hashlib.sha256(event.snapshot.encode()).hexdigest())

    def test_p2_t27_write_freeze(self):
        c, i = self.active_contract()
        m = self.approve_measurement(self.measurement(c, i))
        for vals in ({'name': 'Edit'}, {'active': False}, {'evidence_reference': 'Replacement'}, {'review_notes': 'Edit'}):
            self.denied(lambda: m.sudo().write(vals))
        self.denied(lambda: m.line_ids.sudo().write({'current_quantity': 1}))

    def test_p2_t28_delete_freeze(self):
        c, i = self.active_contract()
        m = self.approve_measurement(self.measurement(c, i))
        self.denied(m.sudo().unlink)
        self.denied(m.line_ids.sudo().unlink)

    def test_p2_t29_bypasses(self):
        c, i = self.active_contract()
        m = self.approve_measurement(self.measurement(c, i))
        self.denied(lambda: m.with_context(bypass=True, force=True).write({'line_ids': [Command.clear()]}))
        self.denied(lambda: m.line_ids.copy())
        self.denied(lambda: m.copy())
        self.denied(lambda: self.model('measurement', 'engineer').with_context(default_state='approved').create({'contract_id': c.id}))
        other = self.measurement(c)
        self.denied(lambda: m.line_ids.write({'measurement_id': other.id}))
        self.env['ir.model.data'].create({'module': '__export__', 'name': 'p2_immutable_line',
            'model': 'gt.boq.measurement.line', 'res_id': m.line_ids.id})
        result = m.line_ids.with_user(self.users['engineer']).load(
            ['id', 'current_quantity'], [['__export__.p2_immutable_line', '1']])
        self.assertTrue(any(message['type'] == 'error' for message in result['messages']))
        self.assertEqual(m.line_ids.current_quantity, 10)

    def test_p2_t30_technical_fields(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.denied(lambda: m.write({'name': 'Mixed input bypass', 'excess_acknowledged': True,
                                     'approval_reference': 'Engineer supplied approval'}))
        self.assertFalse(m.excess_acknowledged)
        self.assertFalse(m.approval_reference)
        for vals in ({'state': 'approved'}, {'approval_snapshot': '{}'}, {'approved_by_id': self.users['manager'].id},
                     {'company_id': self.company.id}, {'approval_sequence': 99}):
            self.denied(lambda: m.write(vals))
        self.denied(lambda: m.line_ids.write({'approved_quantity_snapshot': 99}))
        self.denied(lambda: m.line_ids.with_context(default_approved_quantity_snapshot=99).create({
            'measurement_id': m.id, 'boq_item_id': i.id, 'current_quantity': 1}))

    def test_p2_t31_snapshot_later_measurement(self):
        c, i = self.active_contract()
        m = self.approve_measurement(self.measurement(c, i, 350))
        snapshot = m.approval_snapshot
        self.approve_measurement(self.measurement(c, i, 180))
        self.assertEqual(m.approval_snapshot, snapshot)
        self.assertEqual(m.line_ids.projected_cumulative_quantity, 350)

    def test_p2_t32_master_data_history(self):
        c, i = self.active_contract()
        m = self.approve_measurement(self.measurement(c, i))
        snapshot = m.approval_snapshot
        original_rate = json.loads(snapshot)['lines'][0]['reference_rate']
        self.product.write({'name': 'Renamed', 'list_price': 999})
        self.partner.name = 'Renamed customer'
        self.unit.name = 'Renamed UoM'
        m.line_ids.invalidate_recordset()
        self.assertEqual(m.approval_snapshot, snapshot)
        self.assertEqual(m.line_ids.reference_unit_rate, original_rate)
        self.assertEqual(m.line_ids.description, 'Concrete work')

    def test_p2_t33_partial_correction(self):
        c, i = self.active_contract()
        source = self.approve_measurement(self.measurement(c, i, 100))
        correction = self.approve_measurement(self.correction(source.line_ids, 20))
        self.assertEqual(correction.line_ids.projected_cumulative_quantity, 80)
        self.quantities(i, 80, 0)

    def test_p2_t34_repeated_corrections(self):
        c, i = self.active_contract()
        source = self.approve_measurement(self.measurement(c, i, 100))
        self.approve_measurement(self.correction(source.line_ids, 20))
        self.approve_measurement(self.correction(source.line_ids, 30))
        self.quantities(i, 50, 0)
        self.denied(lambda: self.correction(source.line_ids, 51))

    def test_p2_t35_overcorrection(self):
        c, i = self.active_contract()
        source = self.approve_measurement(self.measurement(c, i, 100))
        self.denied(lambda: self.correction(source.line_ids, 101))
        self.denied(lambda: self.correction(source.line_ids, -10))

    def test_p2_t36_invalid_correction_sources(self):
        c, i = self.active_contract()
        source = self.measurement(c, i, 100)
        self.denied(lambda: self.correction(source.line_ids, 10))
        self.approve_measurement(source)
        adjustment = self.approve_measurement(self.correction(source.line_ids, 10))
        self.denied(lambda: self.correction(adjustment.line_ids, 1))

    def test_p2_t37_correction_contract(self):
        c, i = self.active_contract()
        d, j = self.active_contract()
        source = self.approve_measurement(self.measurement(c, i, 100))
        self.denied(lambda: self.measurement(d, measurement_type='correction', correction_reason='Cross contract',
            line_ids=[Command.create({'boq_item_id': j.id, 'current_quantity': 10,
                                     'correction_source_line_id': source.line_ids.id})]))

    def test_p2_t38_pending_correction(self):
        c, i = self.active_contract()
        source = self.approve_measurement(self.measurement(c, i, 100))
        correction = self.correction(source.line_ids, 10)
        self.verify_measurement(correction)
        self.quantities(i, 100, 0, -10)
        self.approve_measurement(correction, verified=True)
        self.quantities(i, 90, 0)

    def test_p2_t39_excess_reduction(self):
        c, i = self.active_contract()
        source = self.approve_measurement(self.measurement(c, i, 550))
        correction = self.approve_measurement(self.correction(source.line_ids, 40))
        self.quantities(i, 510, 10)
        self.assertEqual(correction.line_ids.excess_reduction_quantity, 40)

    def test_p2_t43_atomic_rollback(self):
        c, i = self.active_contract()
        m = self.measurement(c, i, 530)
        self.verify_measurement(m)
        manager = m.with_user(self.users['manager'])
        manager.write({'approval_reference': 'Rollback', 'review_notes': 'Checked', 'excess_acknowledged': True})
        before = len(m.audit_ids)
        original = type(manager)._event
        def injected(records, *args, **kwargs):
            original(records, *args, **kwargs)
            raise ValidationError('Injected failure after approval audit insertion')
        with patch.object(type(manager), '_event', injected):
            self.denied(manager.action_approve)
        m.invalidate_recordset()
        self.assertEqual(m.state, 'verified')
        self.assertFalse(m.approval_snapshot)
        self.assertFalse(m.line_ids.approved_quantity_snapshot)
        self.assertEqual(len(m.audit_ids), before)
        self.quantities(i, 0, 0, 530)

    def test_p2_t44_company_isolation(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        user = self.users['viewer']
        user.write({'company_ids': [Command.set([self.company2.id])], 'company_id': self.company2.id})
        self.assert_company_isolated(m, user)
        self.assert_company_isolated(m.line_ids, user)
        self.assertFalse(self.model('measurement', 'viewer')._read_group([], ['contract_id'], ['__count']))

    def test_p2_t45_project_isolation(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.assert_company_isolated(m, self.outsider)
        self.denied(lambda: self.model('measurement', 'surveyor').with_user(self.outsider).create({
            'contract_id': c.id, 'location_description': 'Unauthorized'}))
        self.project.write({'privacy_visibility': 'invited_users'})
        self.project.message_unsubscribe(partner_ids=self.users['viewer'].partner_id.ids)
        self.assertFalse(m.with_user(self.users['viewer']).search([('id', '=', m.id)]))

    def test_p2_t46_engineer_boundaries(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.denied(lambda: m.with_user(self.users['surveyor']).write({'name': 'Someone else draft'}))
        m.action_submit()
        self.denied(lambda: m.write({'evidence_reference': 'Edit after submit'}))
        self.denied(lambda: m.line_ids.write({'current_quantity': 20}))

    def test_p2_t47_surveyor_boundaries(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.verify_measurement(m)
        self.denied(lambda: m.with_user(self.users['surveyor']).action_approve())
        self.denied(lambda: m.with_user(self.users['manager']).write({'line_ids': [Command.clear()]}))

    def test_p2_t48_billing_boundaries(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        self.assertFalse(m.with_user(self.users['billing']).search([('id', '=', m.id)]))
        self.approve_measurement(m)
        self.assertEqual(m.with_user(self.users['billing']).read(['state'])[0]['state'], 'approved')
        self.denied(lambda: m.with_user(self.users['billing']).write({'evidence_notes': 'Edit'}))
        self.denied(lambda: m.line_ids.with_user(self.users['billing']).write({'current_quantity': 1}))

    def test_p2_t49_attachment_download(self):
        c, i = self.active_contract()
        m = self.measurement(c, i)
        a = self.env['ir.attachment'].with_user(self.users['engineer']).create({
            'name': 'Site photo', 'raw': b'measurement evidence', 'res_model': m._name, 'res_id': m.id})
        binary = self.env['ir.binary']
        self.assertEqual(binary.with_user(self.users['viewer'])._find_record(res_id=a.id, field='raw').id, a.id)
        token = a._get_raw_access_token()
        for user in (self.outsider, self.env.ref('base.public_user')):
            self.denied(lambda: binary.with_user(user)._find_record(res_id=a.id, field='raw', access_token=token))
            self.denied(lambda: a.with_user(user).read(['raw']))
        self.denied(lambda: a.write({'public': True}))
        self.denied(lambda: a.write({'res_model': 'res.partner', 'res_id': self.partner.id}))

    def test_p2_t50_attachment_freeze(self):
        c, i = self.active_contract()
        m = self.measurement(c, i, evidence_reference=False)
        self.denied(m.action_submit)
        a = self.env['ir.attachment'].with_user(self.users['engineer']).create({
            'name': 'Signed sheet', 'raw': b'signed evidence', 'res_model': m._name, 'res_id': m.id})
        self.approve_measurement(m)
        for vals in ({'raw': b'replace'}, {'name': 'Changed'}, {'res_id': 0}, {'access_token': 'token'}):
            self.denied(lambda: a.sudo().write(vals))
        self.denied(a.sudo().unlink)
        self.assertEqual(json.loads(m.approval_snapshot)['attachments'][0]['checksum'], a.checksum)
        self.denied(lambda: self.env['ir.attachment'].with_user(self.users['engineer']).with_context(
            default_res_model=m._name, default_res_id=m.id).create({'name': 'Bypass', 'raw': b'x'}))

    def test_p2_t51_smart_counts(self):
        c, i = self.active_contract()
        self.approve_measurement(self.measurement(c, i, 530))
        draft = self.measurement(c, i)
        draft.action_submit()
        c.invalidate_recordset()
        self.assertEqual(c.measurement_count, 2)
        self.assertEqual(c.pending_measurement_count, 1)
        self.assertEqual(c.excess_item_count, 1)
        self.assertEqual(c.with_user(self.users['billing']).measurement_count, 1)
        self.assertEqual(c.with_user(self.users['billing']).pending_measurement_count, 0)
        self.assertEqual(c.action_measurements()['domain'], [('contract_id', '=', c.id)])
        self.assertEqual(i.action_measurements()['domain'][1], ('state', '=', 'approved'))

    def test_p2_t52_activities(self):
        c, i = self.active_contract()
        m = self.measurement(c, i, 530)
        m.action_submit()
        activities = m.activity_ids
        self.assertEqual(len(activities), 2)  # Surveyor and administrator.
        m._activities('Verification required')
        self.assertEqual(m.activity_ids, activities)
        reviewer = m.with_user(self.users['surveyor'])
        reviewer.write({'review_notes': 'Checked'})
        reviewer.action_verify()
        self.assertEqual(len(m.activity_ids), 1)
        self.assertEqual(m.activity_ids.user_id, self.users['manager'])
        self.approve_measurement(m, verified=True)
        self.assertIn('Approved excess', m.activity_ids.summary)
        self.approve_measurement(self.correction(m.line_ids, 30))
        self.assertFalse(m.activity_ids)
        # A designated contact with read access alone cannot approve. Route to
        # assigned managers, excluding even a multi-role preparer.
        self.users['engineer'].group_ids += self.env.ref(P + 'group_manager')
        for contact in ('engineer', 'viewer'):
            other = self.contract(manager_id=self.users[contact].id)
            item = self.item(other)
            self.approve(other)
            next_sheet = self.measurement(other, item, 1)
            self.verify_measurement(next_sheet)
            self.assertEqual(set(next_sheet.activity_ids.user_id.ids),
                             {self.users['manager'].id, self.users['admin'].id})

    def test_p2_t53_add_wizard(self):
        c, i = self.active_contract()
        m = self.measurement(c)
        w = self.model('add.items', 'engineer').create({'measurement_id': m.id, 'item_ids': [Command.set(i.ids)]})
        w.action_load()
        self.assertEqual(w.line_ids.current_quantity, 0)
        self.assertEqual(w.line_ids.remaining_quantity, 500)
        self.denied(w.action_add)
        w.line_ids.current_quantity = 12
        w.action_add()
        self.assertEqual(m.line_ids.current_quantity, 12)
        self.denied(w.action_add)
        self.denied(lambda: w.with_user(self.outsider).action_add())
        self.denied(lambda: self.model('add.items', 'surveyor').with_user(self.outsider).create({'measurement_id': m.id}))
        self.denied(lambda: self.model('add.items.line', 'surveyor').with_user(self.outsider).create({
            'wizard_id': w.id, 'boq_item_id': i.id, 'current_quantity': 1}))
        self.denied(lambda: w.line_ids.write({'original_quantity': 999}))

    def test_p2_t54_correction_wizard(self):
        c, i = self.active_contract()
        m = self.approve_measurement(self.measurement(c, i, 100))
        w = self.model('correction.wizard', 'engineer').create({'measurement_id': m.id,
            'source_line_id': m.line_ids.id, 'correction_quantity': 20, 'reason': 'Remeasured',
            'evidence_reference': 'Engineer correction 01'})
        self.assertEqual(w.remaining_quantity, 100)
        action = w.action_create()
        correction = self.model('measurement', 'engineer').browse(action['res_id'])
        self.assertEqual(correction.state, 'draft')
        self.assertEqual(correction.line_ids.correction_source_line_id, m.line_ids)
        self.approve_measurement(correction)
        w.invalidate_recordset()
        self.assertEqual(w.remaining_quantity, 80)
        self.denied(lambda: w.with_user(self.outsider).action_create())
        self.denied(lambda: self.model('correction.wizard', 'surveyor').with_user(self.outsider).create({
            'measurement_id': m.id, 'source_line_id': m.line_ids.id, 'correction_quantity': 1,
            'reason': 'Unrelated source', 'evidence_reference': 'Unauthorized'}))
        self.denied(lambda: w.write({'contract_id': c.id}))
        opened = m.with_user(self.users['engineer']).action_correction()
        w2 = self.model('correction.wizard', 'engineer').browse(opened['res_id'])
        self.assertTrue(w2.exists())
        self.denied(w2.action_create)
        w2.write({'correction_quantity': 10, 'reason': 'Photographed correction'})
        evidence = self.env['ir.attachment'].with_user(self.users['engineer']).create({
            'name': 'Correction photo', 'raw': b'correction evidence', 'res_model': w2._name, 'res_id': w2.id})
        self.denied(lambda: evidence.write({'public': True}))
        self.denied(lambda: evidence.with_user(self.outsider).read(['raw']))
        self.denied(lambda: evidence.with_user(self.users['surveyor']).read(['raw']))
        self.denied(lambda: w2.with_user(self.users['surveyor']).read(['source_line_id']))
        self.assertFalse(w2.with_user(self.users['surveyor']).search([('id', '=', w2.id)]))
        w2.write({'attachment_ids': [Command.link(evidence.id)]})
        action = w2.action_create()
        adjustment = self.model('measurement', 'engineer').browse(action['res_id'])
        self.assertEqual(evidence.res_model, adjustment._name)
        self.assertEqual(evidence.res_id, adjustment.id)
        self.approve_measurement(adjustment)
        self.denied(evidence.unlink)

    def test_p2_t56_original_totals(self):
        c, i = self.active_contract()
        amount = c.original_amount
        self.approve_measurement(self.measurement(c, i, 530))
        self.assertEqual(c.original_amount, amount)
        self.assert_currency_total(c)

    def test_p2_t57_original_immutability(self):
        c, i = self.active_contract()
        self.approve_measurement(self.measurement(c, i, 530))
        self.denied(lambda: i.write({'quantity': 530}))
        self.denied(lambda: c.write({'original_amount': 0}))
        self.denied(lambda: c.evidence_ids.sudo().unlink())

    def test_p2_t60_backend_ui_contract(self):
        c, i = self.active_contract()
        # Drive the actual form onchange, including the parent warning, before save.
        draft = self.measurement(c, i, 450)
        form = Form(draft)
        self.assertFalse(form.has_excess_quantity)
        with form.line_ids.edit(0) as line:
            line.current_quantity = 530
            self.assertEqual(line.projected_cumulative_quantity, 530)
            self.assertEqual(line.excess_quantity, 30)
        self.assertTrue(form.has_excess_quantity)
        self.assertEqual(form.excess_item_count, 1)
        self.assertEqual(draft.line_ids.current_quantity, 450)
        for who, user in self.users.items():
            model = self.env['gt.boq.measurement'].with_user(user)
            for kind in ('list', 'form', 'search'):
                arch = etree.fromstring(model.get_view(view_type=kind)['arch'])
                self.assertEqual(arch.tag, kind)
                if kind == 'form':
                    buttons = set(arch.xpath('//button[@type="object"]/@name'))
                    self.assertEqual('action_approve' in buttons, who in ('manager', 'admin'))
                    self.assertEqual('action_verify' in buttons, who in ('surveyor', 'admin'))
                    self.assertEqual('action_submit' in buttons, who in ('engineer', 'surveyor', 'admin'))
                    self.assertEqual('action_reject' in buttons, who in ('manager', 'admin'))
            self.env['gt.boq.contract'].with_user(user).get_view(view_type='form')
            menus = self.env['ir.ui.menu'].with_user(user)._visible_menu_ids()
            self.assertEqual(self.env.ref(P + 'menu_pending_approval').id in menus, who in ('manager', 'admin'))
        fields = self.model('measurement.line', 'engineer').fields_get()
        self.assertEqual(fields['reference_unit_rate']['currency_field'], 'currency_id')
        self.assertIn('contract_id', fields['boq_item_id']['domain'])
        self.assertTrue(fields['current_quantity']['required'])
        self.model('add.items', 'engineer').get_view(view_type='form')
        self.model('correction.wizard', 'engineer').get_view(view_type='form')
        self.model('item').get_view(view_id=self.env.ref(P + 'excess_item_list').id, view_type='list')


@tagged('post_install', '-at_install')
class TestPhase2Performance(MeasurementCase):
    def test_p2_t55_representative_dataset(self):
        start = time.perf_counter()
        c = self.contract()
        section = self.section(c)
        items = self.model('item').create([{'contract_id': c.id, 'section_id': section.id, 'code': 'PERF%04d' % n,
            'name': 'Measured work %s' % n, 'product_id': self.product.id, 'uom_id': self.unit.id,
            'quantity': 500, 'unit_rate': 10} for n in range(500)])
        self.approve(c)
        sheets = self.model('measurement', 'engineer').create([{'contract_id': c.id,
            'measurement_date': '2026-06-15', 'period_start': '2026-06-01', 'period_end': '2026-06-30',
            'location_description': 'Distinct site area %s' % n, 'evidence_reference': 'PERF%s' % n} for n in range(10)])
        lines = self.model('measurement.line', 'engineer').create([{'measurement_id': m.id, 'boq_item_id': i.id,
            'current_quantity': 1} for m in sheets for i in items])
        self.assertEqual(len(lines), 5000)
        self.approve_measurement(sheets[0])
        # A second company and contract are represented without mixing UoMs or
        # leaking counts into the current company's result.
        admin = self.users['admin']
        admin.company_ids += self.company2
        project2 = self.env['project.project'].create({'name': 'Performance company B', 'company_id': self.company2.id,
            'partner_id': self.partner.id, 'privacy_visibility': 'employees'})
        model2 = self.env['gt.boq.contract'].with_user(admin).with_company(self.company2)
        d = model2.create({'name': 'Company B performance', 'project_id': project2.id, 'partner_id': self.partner.id,
            'contract_date': '2026-01-01', 'start_date': '2026-01-02', 'expected_end_date': '2026-12-31'})
        self.assertNotEqual(c.company_id, d.company_id)
        before = self.cr.sql_log_count
        preview_start = time.perf_counter()
        items.invalidate_recordset()
        items.mapped('measured_quantity')
        queries = self.cr.sql_log_count - before
        self.assertTrue(all(i.measured_quantity == 1 for i in items))
        self.assertLess(queries, 80, 'Quantity summary must aggregate in batches, not per item')
        _logger.info('P2 PERFORMANCE: items=500 lines=5000 companies=2 contracts=2 summary_queries=%s summary_seconds=%.4f total_seconds=%.4f',
                     queries, time.perf_counter() - preview_start, time.perf_counter() - start)
