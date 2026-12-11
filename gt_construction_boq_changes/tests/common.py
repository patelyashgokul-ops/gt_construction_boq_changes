from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, new_test_user

P = 'gt_construction_boq_changes.'


class BoqCase(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.company2 = cls.env['res.company'].create({'name': 'GT097 Company B'})
        cls.users = {}
        for role in ('viewer', 'engineer', 'surveyor', 'manager', 'billing', 'admin'):
            cls.users[role] = new_test_user(cls.env,context={'no_reset_password':True}, login='gt097_' + role,
                groups='base.group_user,project.group_project_user,' + P + 'group_' + role,
                company_id=cls.company.id, company_ids=[Command.set([cls.company.id])])
        cls.outsider = new_test_user(cls.env,context={'no_reset_password':True}, login='gt097_outsider',
            groups='base.group_user,project.group_project_user,' + P + 'group_surveyor',
            company_id=cls.company.id, company_ids=[Command.set([cls.company.id])])
        cls.partner = cls.env['res.partner'].create({'name': 'GT097 Customer'})
        cls.project = cls.env['project.project'].create({'name': 'GT097 Project', 'partner_id': cls.partner.id,
            'company_id': cls.company.id, 'privacy_visibility': 'employees'})
        cls.unit = cls.env.ref('uom.product_uom_unit')
        cls.hour = cls.env.ref('uom.product_uom_hour')
        cls.product = cls.env['product.product'].create({'name': 'GT097 Construction Service', 'type': 'service',
            'sale_ok': True, 'uom_id': cls.unit.id})
        cls.currency = cls.env['res.currency'].create({'name': 'G97', 'symbol': 'G', 'rounding': 0.001})

    def model(self, name, role='surveyor'):
        return self.env['gt.boq.' + name].with_user(self.users[role])

    def contract(self, **values):
        vals = {'name': 'GT097 Contract', 'partner_id': self.partner.id, 'project_id': self.project.id,
            'contract_date': '2026-01-01', 'start_date': '2026-01-02', 'expected_end_date': '2026-12-31',
            'manager_id': self.users['manager'].id,
            'assigned_user_ids': [Command.set([u.id for u in self.users.values()])]}
        vals.update(values)
        return self.model('contract').create(vals)

    def section(self, contract, code='S1'):
        return self.model('section').create({'contract_id': contract.id, 'code': code, 'name': 'Structure'})

    def item(self, contract, section=None, **values):
        section = section or self.section(contract)
        vals = {'contract_id': contract.id, 'section_id': section.id, 'code': 'I1', 'name': 'Concrete work',
            'product_id': self.product.id, 'uom_id': self.unit.id, 'quantity': 2, 'unit_rate': 10.125}
        vals.update(values)
        return self.model('item').create(vals)

    def ready(self):
        c = self.contract()
        return c, self.item(c)

    def approve(self, c):
        c.action_submit()
        reviewer = c.with_user(self.users['manager'])
        reviewer.write({'approval_reference': 'Client-001', 'approval_notes': 'Original BOQ checked'})
        reviewer.action_approve()
        return reviewer

    def denied(self, callback, errors=(AccessError, UserError, ValidationError)):
        with self.assertRaises(errors), self.cr.savepoint():
            callback()

    def assert_company_isolated(self, record, user):
        model=self.env[record._name].with_user(user)
        self.assertFalse(model.search([('id','in',record.ids)]))
        self.denied(lambda:record.with_user(user).read())

    def assert_currency_total(self, contract):
        expected=sum(contract.currency_id.round(i.quantity*i.unit_rate) for i in contract.item_ids)
        self.assertAlmostEqual(contract.original_amount,expected,places=contract.currency_id.decimal_places)

