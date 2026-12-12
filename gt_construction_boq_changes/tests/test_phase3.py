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

    def test_mixed_decrease_reprice_refill(self):
        self.setup_contract(100, 100)
        t = self.w.tranche_ids
        self.accept(q=20, rate=120)
        t2 = self.w.tranche_ids[-1]
        v = self.accept('decrease', 15, 0, [(t, 5), (t2, 10)])
        self.assertEqual(v.deduction_amount, -1700)
        self.assertEqual(self.w.authorized_amount, 10700)
        first = self.measure(100)
        self.assertEqual(first.line_ids.allocation_ids.mapped('allocated'), [95, 5])
        self.assertEqual(first.line_ids.allocation_ids.mapped('rate'), [100, 120])
        for kind, rate in [('decrease', 0), ('rate', 150)]:
            bad = self.draft(kind, 6, rate, [(t2, 6)])
            self.denied(bad.action_submit)
        second = self.measure(10)
        self.assertEqual(self.w.excess_quantity, 5)
        self.approve_measurement(self.correction(first.line_ids, 8))
        self.assertEqual(self.w.excess_quantity, 0)
        self.assertEqual((t.available, t2.available), (0, 3))
        self.assertEqual(second.line_ids.allocation_ids.filtered(lambda e: e.kind == 'reallocate').mapped('allocated'), [3, 2])
        self.assertEqual(self.w.authorized_amount, 10700)
        self.assertEqual(first.line_ids.allocation_ids.filtered(lambda e: e.kind == 'reverse').mapped('rate'), [120, 100])

    def test_restored_historical_rate(self):
        self.setup_contract(100, 100)
        t = self.w.tranche_ids
        m = self.measure(40)
        self.accept('rate', 60, 120, [(t, 60)])
        self.approve_measurement(self.correction(m.line_ids, 10))
        self.assertEqual((t.available, t.rate, self.w.authorized_amount), (10, 100, 11200))
        self.assertEqual(self.w.tranche_ids[-1].available, 60)
        self.assertEqual(self.measure(5).line_ids.allocation_ids.rate, 100)

    def test_omit_and_restore(self):
        self.setup_contract()
        v = self.draft('omit', 0, 0)
        m = self.measurement(self.c, self.i)
        self.verify_measurement(m)
        self.denied(v.action_submit)
        self.approve_measurement(m, verified=True)
        self.denied(v.action_submit)
        self.approve_measurement(self.correction(m.line_ids, 10))
        self.decide(self.send(v))
        self.assertTrue(self.w.omitted)
        self.assertTrue(self.c.current_revision_id.line_ids.omitted)
        self.denied(lambda: self.measurement(self.c, self.i))
        self.denied(self.draft('new', proposed_item_code=' i1 ').action_submit)
        self.accept()
        self.assertFalse(self.w.omitted)
        self.assertEqual((self.w.quantity, self.w.authorized_quantity), (500, 50))

    def test_pending_roles_versions(self):
        self.setup_contract()
        v = self.draft(role='admin')
        v.action_submit()
        v.review_notes = 'Reviewed'
        self.denied(v.action_internal)
        self.denied(v.with_user(self.users['surveyor']).action_internal)
        self.denied(v.with_user(self.users['engineer']).action_internal)
        self.denied(v.with_user(self.outsider).action_internal)
        manager = v.with_user(self.users['manager'])
        manager.action_internal()
        self.assertEqual(self.c.pending_additions, 350000)
        self.assertEqual(self.c.revised_amount, self.c.original_amount)
        self.assertEqual(self.w.authorized_quantity, 500)
        manager.action_send()
        self.denied(manager.action_send)
        self.assertEqual(len(v.sudo().mail_ids), 1)
        manager.action_resend()
        self.assertEqual(len(v.sudo().mail_ids), 2)
        self.assertEqual(len(v.activity_ids), 1)
        old = v.proposal_digest
        manager.decision_reason = 'Recheck rate'
        manager.action_return()
        self.assertFalse(v.proposal_digest)
        self.assertTrue(v.log_ids.filtered(lambda r: r.proposal_digest == old))
        self.send(v)
        self.assertEqual(v.proposal_version, 2)
        self.assertNotEqual(v.proposal_digest, old)
        target = v.with_user(self.client)._portal_records(v.id)
        self.denied(lambda: target._client_decide('1', old, 'approve', 'yes'))
        self.denied(lambda: self.decide(v, 'reject', ' '))
        self.decide(v, 'reject', 'Insufficient detail')
        self.assertEqual(v.rejection_reason, 'Insufficient detail')
        copy = v.copy()
        self.assertNotEqual(v.reference, copy.reference)
        self.assertFalse(copy.internal_approved_by_id)
        self.assertEqual(copy.state, 'draft')

    def test_stale_conflicts_and_measurements(self):
        self.setup_contract()
        a = self.send(self.draft())
        b = self.send(self.draft())
        self.decide(a)
        self.assertTrue(b.stale)
        self.denied(lambda: self.decide(b))
        t = self.w.tranche_ids[0]
        c = self.send(self.draft('rate', 500, 7500, [(t, 500)]))
        self.measure(5)
        self.assertTrue(c.stale)
        self.denied(lambda: self.decide(c))
        self.assertEqual(self.c.current_revision_id.revision_number, 1)

    def test_precision_and_comparison(self):
        self.setup_contract(2, 10, currency_id=self.currency.id)
        old = self.c.current_revision_id
        for q in (float('inf'), float('nan'), -1, 0.000001):
            self.denied(lambda: self.draft(q=q))
        self.accept(q=1, rate=0.01256)
        self.assertEqual(self.w.authorized_amount, 20.013)
        self.assertEqual(self.c.approved_net, 0.013)
        wizard = self.model('compare').create(dict(contract_id=self.c.id, before_id=old.id,
            after_id=self.c.current_revision_id.id))
        row = list(wizard._rows())[0]
        self.assertEqual((row[0], row[1], row[4]), ('I1', 2, 3))
        self.assertIn('0.01256', row[5])
        self.assertIn('0.013', wizard.comparison)

    def test_isolation_and_bypasses(self):
        self.setup_contract()
        v = self.draft()
        self.denied(lambda: v.write({'state': 'approved'}))
        self.denied(lambda: v.line_ids.write({'financial_impact': 1}))
        self.denied(lambda: v.line_ids.write({'variation_id': self.draft().id}))
        self.denied(lambda: self.model('variation').with_context(default_state='approved').create(
            dict(contract_id=self.c.id, name='Bypass', change_reason='Test')))
        self.denied(lambda: v.with_user(self.client).read())
        self.denied(lambda: v.with_user(self.users['manager']).sudo()._client_decide('1', '', 'approve', 'yes'))
        self.assertFalse(v.with_user(self.users['billing']).has_access('read'))
        self.send(v)
        self.decide(v)
        self.denied(lambda: v.write({'name': 'Altered'}))
        self.denied(v.action_cancel)
        self.denied(v.line_ids.unlink)
        self.denied(v.copy)
        self.denied(lambda: self.decide(v))
        self.assertEqual(self.c.approved_count, 1)
        for rows in (self.w, self.c.revision_ids, self.c.revision_ids.line_ids,
                     self.w.tranche_ids, self.w.event_ids, v.log_ids):
            self.denied(lambda: rows.sudo().write({'contract_id': self.c.id}))
            self.denied(rows.sudo().unlink)
            self.denied(lambda: rows.sudo().create({'contract_id': self.c.id}))
            self.denied(lambda: rows.with_user(self.outsider).export_data(['id']))
            self.assertFalse(rows.with_user(self.outsider)._read_group([('id', 'in', rows.ids)], ['contract_id']))
        admin = self.users['admin']
        admin.company_ids += self.company2
        for rows in (v, v.line_ids, self.w, self.c.revision_ids, self.w.tranche_ids, self.w.event_ids, v.log_ids):
            isolated = rows.with_user(admin).with_context(allowed_company_ids=self.company2.ids)
            self.assertFalse(isolated.search([('id', 'in', rows.ids)]))
            self.denied(isolated.read)
        self.project.write({'privacy_visibility': 'invited_users'})
        self.assertFalse(v.with_user(self.users['surveyor']).has_access('read'))

    def test_rollback_and_replay(self):
        self.setup_contract()
        self.measure(520)
        v = self.send(self.draft())
        events = self.w.event_ids.ids
        original = type(v)._move

        def fail_after_approval(record, *args, **kwargs):
            original(record, *args, **kwargs)
            raise ValidationError('Simulated failure after approval')

        with patch.object(type(v), '_move', fail_after_approval), self.assertRaises(ValidationError):
            self.decide(v)
        self.assertEqual(v.state, 'awaiting_client')
        self.assertEqual(self.w.event_ids.ids, events)
        self.assertEqual(len(self.c.revision_ids), 1)
        self.assertEqual(self.w.excess_quantity, 20)
        self.decide(v)
        self.assertEqual(self.w.excess_quantity, 0)
        self.denied(lambda: self.decide(v))
        self.assertEqual(len(self.c.revision_ids), 2)

    def test_repeat_history(self):
        self.setup_contract()
        m = self.measure(530)
        self.approve_measurement(self.correction(m.line_ids, 10))
        def evidence():
            return (self.c.revision_ids.ids, self.c.work_item_ids.ids, self.c.tranche_ids.ids,
                    self.w.event_ids.ids, self.c.evidence_ids.mapped('digest'), m.approval_snapshot)
        expected = evidence()
        for _ in range(2):
            self.c.sudo()._migrate_commercial()
            self.assertEqual(evidence(), expected)
        self.assertFalse(self.env['gt.boq.contract'].search_count([('commercial_issue', '!=', False)]))

    def test_form_contract_rpc_import(self):
        from odoo.service.model import call_kw
        self.setup_contract()
        self.measure(510)
        action = self.w.action_variation()
        form = Form(self.model('variation').with_context(**action['context']))
        form.change_reason = 'Measured excess'
        with form.line_ids.edit(0) as line:
            self.assertEqual(line.current_excess_quantity, 10)
            line.proposed_quantity = 10
            line.proposed_unit_rate = 100
            line.justification = 'Survey'
            line.evidence_reference = 'Field check'
        v = form.save()
        self.assertEqual(v.net_variation_amount, 1000)
        self.denied(lambda: call_kw(v, '_client_decide', [v.ids], {}))
        self.denied(lambda: call_kw(v, 'write', [v.ids, {'state': 'approved'}], {}))
        result = self.model('variation').load(['.id', 'state'], [[str(v.id), 'Approved']])
        self.assertTrue(result['messages'])
        self.assertEqual(v.state, 'draft')
        self.send(v)
        for role, user in self.users.items():
            model = v.with_user(user)
            for kind in ('list', 'search', 'form'):
                arch = etree.fromstring(model.get_view(view_type=kind)['arch'])
                self.assertEqual(arch.tag, kind)
            actions = arch.xpath('//button/@name')
            self.assertEqual('action_submit' in actions, role in ('surveyor', 'admin'))
            self.assertEqual('action_internal' in actions, role in ('manager', 'admin'))
            self.assertEqual(model.fields_get()['net_variation_amount']['currency_field'], 'currency_id')
            self.assertEqual(self.c.with_user(user).awaiting_count, int(role in ('manager', 'admin', 'surveyor')))
            self.assertIn(self.env.ref(P + 'menu_current').id, self.env['ir.ui.menu'].with_user(user)._visible_menu_ids())
            self.assertEqual(self.c.with_user(user).action_revisions()['res_model'], 'gt.boq.revision')
        self.assertIn('contract_id', self.model('variation.line').fields_get()['work_item_id']['domain'])
        self.assertTrue(self.model('variation.line').fields_get()['justification']['required'])
        self.decide(v)
        self.assertEqual(self.c.revised_amount, 3251000)

    def test_p3_t68_dataset(self):
        start = time.perf_counter()
        self.c = self.contract()
        section = self.section(self.c)
        items = self.model('item').create([dict(contract_id=self.c.id, section_id=section.id,
            code=f'W{n:04}', name=f'Concrete {n}', product_id=self.product.id, uom_id=self.unit.id,
            quantity=10, unit_rate=100) for n in range(500)])
        self.approve(self.c)
        self.w = self.c.work_item_ids[0]
        self.grant = self.model('client', 'manager').create(dict(contract_id=self.c.id, user_id=self.client.id))
        admin = self.users['admin']
        admin.company_ids += self.company2
        project = self.env['project.project'].create(dict(name='P3 second project', company_id=self.company2.id,
            privacy_visibility='employees', partner_id=self.partner.id))
        other = self.model('contract', 'admin').with_company(self.company2).create(dict(
            name='P3 second contract', partner_id=self.partner.id, project_id=project.id,
            contract_date='2026-01-01', start_date='2026-02-01', expected_end_date='2026-12-31'))
        self.assertNotEqual(other.company_id, self.c.company_id)
        sheets = self.model('measurement', 'engineer').create([dict(contract_id=self.c.id,
            location_description=f'Floor {n}', evidence_reference=f'Site {n}') for n in range(10)])
        lines = self.model('measurement.line', 'engineer').create([dict(measurement_id=m.id,
            boq_item_id=i.id, current_quantity=12 if m == sheets[0] else 1) for m in sheets for i in items])
        self.assertEqual(len(lines), 5000)
        self.approve_measurement(sheets[0])
        before = time.perf_counter()
        self.accept(q=1, rate=120)
        self.accept(q=3, rate=130)
        elapsed = time.perf_counter() - before
        self.assertEqual(self.w.tranche_ids.mapped('allocated'), [10, 1, 1])
        self.assertEqual(self.c.revised_amount, 500510)
        self.assertEqual(len(self.c.revision_ids.line_ids), 1500)
        self.env.invalidate_all()
        batch = time.perf_counter()
        count = self.cr.sql_log_count
        self.c.work_item_ids._reconcile()
        self.assertEqual(sum(self.c.work_item_ids.mapped('excess_quantity')), 998)
        _logger.info('P3 PERFORMANCE: 500 work items, 5000 lines, 2 companies, 2 projects, 3 revisions, '
                     '2 changes %.3fs, reconciliation %.3fs (%s queries), total %.3fs',
                     elapsed, time.perf_counter() - batch, self.cr.sql_log_count - count, time.perf_counter() - start)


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
        sheet = self.measurement(self.c)
        wizard = self.model('add.items', 'engineer').create(dict(measurement_id=sheet.id,
            work_ids=[Command.set(work.ids)]))
        wizard.action_load()
        self.assertEqual(wizard.line_ids.authorized_quantity, 100)
        wizard.line_ids.current_quantity = 1
        wizard.action_add()
        self.approve_measurement(sheet)
        self.assertFalse(sheet.line_ids.boq_item_id)
        self.assertEqual(work.measured_quantity, 1)
        correction = self.model('correction.wizard', 'engineer').create(dict(measurement_id=sheet.id,
            source_line_id=sheet.line_ids.id, correction_quantity=1, reason='Site recheck', evidence_reference='Site 12'))
        result = correction.action_create()
        self.approve_measurement(self.model('measurement', 'engineer').browse(result['res_id']))
        self.assertEqual(work.measured_quantity, 0)
        self.assertEqual(work.tranche_ids.available, 100)
        self.assertEqual(self.c.current_revision_id.revised_contract_amount, 3660000)
        for record in (v, new, work, work.event_ids, self.c.current_revision_id, self.c.current_revision_id.line_ids):
            self.denied(lambda: record.with_user(self.other).read())
        self.assertEqual(before, self.env['account.move'].search_count([]))
        self.assertFalse(self.env['gt.boq.certificate'].search_count([('contract_id', '=', self.c.id)]))
        _logger.info('P3 Concrete 3250000 + 350000 + 10000 + 50000 = 3660000 reconciled by HTTP')

    def test_http_security_and_evidence(self):
        self.setup_contract()
        v = self.draft()
        files = self.env['ir.attachment'].with_user(self.users['surveyor']).create([
            dict(name='site.txt', raw=b'client document', res_model=v._name, res_id=v.id),
            dict(name='private.txt', raw=b'private evidence', res_model=v._name, res_id=v.id)])
        shared, private = files
        v.write({'shared_ids': [Command.link(shared.id)], 'internal_ids': [Command.link(private.id)]})
        self.send(v)
        url = f'/my/construction-variations/{v.id}'
        for method in ('GET', 'POST'):
            response = self.url_open(url + '/decision?access_token=invalid', method=method, allow_redirects=False)
            self.assertNotEqual(response.status_code, 200)
        self.assertEqual(v.state, 'awaiting_client')
        self.authenticate(self.other.login, self.other.login)
        self.assertEqual(self.url_open(url).status_code, 404)
        self.assertNotIn(v.reference, self.url_open('/my/construction-variations').text)
        self.assertEqual(self.url_open(url + f'/evidence/1/{shared.id}').status_code, 404)
        self.authenticate(self.client.login, self.client.login)
        url, data = self.page(v)
        self.assertIn(v.reference, self.url_open('/my/construction-variations').text)
        self.assertNotIn('private.txt', self.url_open(url).text)
        self.assertEqual(self.url_open(url + f'/evidence/1/{shared.id}').content, b'client document')
        self.assertEqual(self.url_open(url + f'/evidence/1/{private.id}').status_code, 404)
        self.assertEqual(self.url_open(url + f'/evidence/2/{shared.id}').status_code, 404)
        self.assertNotIn(b'private evidence', self.url_open(f'/web/content/{private.id}').content)
        dest = url + '/decision'
        self.assertIn(self.url_open(dest, allow_redirects=False).status_code, [404, 405])
        self.assertEqual(self.url_open(dest, data={k: x for k, x in data.items() if k != 'csrf_token'}).status_code, 400)
        for key in ('partner_id', 'company_id', 'state', 'vid'):
            self.assertEqual(self.url_open(dest, data=dict(data, **{key: '1'})).status_code, 400)
        for extra in (dict(confirm=''), dict(version='0'), dict(fingerprint='invalid'), dict(decision='reject')):
            self.assertEqual(self.url_open(dest, data=dict(data, **extra)).status_code, 409)
        self.grant.action_revoke()
        self.assertEqual(self.url_open(dest, data=data).status_code, 404)
        self.assertEqual(self.url_open(url + f'/evidence/1/{shared.id}').status_code, 404)
        self.grant.action_grant()
        self.http_approve(v)
        self.assertEqual(self.url_open(dest, data=data).status_code, 409)
        for a in files:
            self.denied(lambda: a.write({'raw': b'changed'}))
            self.denied(lambda: a.write({'res_id': 0}))
            self.denied(lambda: a.write({'public': True}))
            self.denied(a.unlink)
        self.assertEqual(len(self.c.revision_ids), 2)

    def test_http_rejection_and_idor(self):
        self.setup_contract()
        v = self.send(self.draft())
        self.authenticate(self.client.login, self.client.login)
        url, data = self.page(v)
        self.setup_contract()
        self.grant.action_revoke()
        self.model('client', 'manager').create(dict(contract_id=self.c.id, user_id=self.other.id))
        foreign = self.send(self.draft())
        other = f'/my/construction-variations/{foreign.id}'
        self.assertEqual(self.url_open(other).status_code, 404)
        self.assertEqual(self.url_open(other + '/decision', data=data).status_code, 404)
        data.update(decision='reject', comment='<script>alert(73)</script>')
        response = self.url_open(url + '/decision', data=data)
        self.assertEqual(response.status_code, 200)
        self.assertIn('&lt;script&gt;', response.text)
        self.assertNotIn('<script>alert(73)</script>', response.text)
        self.env.invalidate_all()
        self.assertEqual(v.state, 'rejected')
        self.assertEqual(v.rejection_reason, data['comment'])
        self.assertEqual(v.contract_id.current_revision_id.revision_number, 0)
        self.assertEqual(self.url_open(url + '/decision', data=data).status_code, 409)
        outsider = portal_user(self.env, self.partner, 'p3_second_company', self.company2)
        self.denied(lambda: self.model('client', 'manager').create(dict(contract_id=self.c.id, user_id=outsider.id)))
        self.authenticate(outsider.login, outsider.login)
        self.assertEqual(self.url_open(url).status_code, 404)
        self.assertEqual(self.url_open(other).status_code, 404)
