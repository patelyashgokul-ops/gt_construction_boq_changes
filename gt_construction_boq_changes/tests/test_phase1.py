import hashlib
import json
from lxml import etree
from odoo import Command
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import TransactionCase, tagged, new_test_user
from odoo.tools import mute_logger

P = 'gt_construction_boq_changes.'


@tagged('post_install', '-at_install')
class TestPhase1(TransactionCase):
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

    def test_t01_installation(self):
        self.assertEqual(self.env['ir.module.module'].search([('name','=','gt_construction_boq_changes')]).state, 'installed')

    def test_t02_valid_contract(self):
        self.assertEqual(self.contract().state, 'draft')

    def test_t03_company_references(self):
        a,b=self.contract(),self.contract()
        self.assertNotEqual(a.reference,b.reference)
        self.assertTrue(a.reference.startswith('BOQ/%s/' % self.company.id))
        self.denied(lambda:self.contract(reference=a.reference))
        multi=new_test_user(self.env,context={'no_reset_password':True},login='gt097_multi',
            groups='base.group_user,project.group_project_user,'+P+'group_admin',
            company_id=self.company.id,company_ids=[Command.set([self.company.id,self.company2.id])])
        project=self.project.copy({'company_id':self.company2.id})
        c2=self.model('contract').with_user(multi).with_company(self.company2).create({
            'name':'Second company contract','company_id':self.company2.id,'partner_id':self.partner.id,
            'project_id':project.id,'contract_date':'2026-01-01','start_date':'2026-01-02',
            'expected_end_date':'2026-12-31'})
        self.assertTrue(c2.reference.startswith('BOQ/%s/' % self.company2.id))
        self.assertNotEqual(c2.reference,a.reference)

    def test_t04_project_customer(self):
        other=self.env['res.partner'].create({'name':'Other client'})
        self.denied(lambda:self.contract(partner_id=other.id))
        self.users['surveyor'].group_ids=[Command.link(self.env.ref('sales_team.group_sale_salesman').id)]
        order=self.env['sale.order'].create({'partner_id':self.partner.id,'company_id':self.company.id})
        linked=self.contract(sale_order_id=order.id,currency_id=order.currency_id.id)
        self.assertEqual(linked.sale_order_id,order)
        self.assertFalse(order.order_line)
        self.denied(lambda:self.contract(sale_order_id=order.id,currency_id=self.currency.id))

    def test_t05_cross_company(self):
        project=self.project.copy({'company_id':self.company2.id})
        self.denied(lambda:self.contract(project_id=project.id))
        self.denied(lambda:self.contract(company_id=self.company2.id))
        c,i=self.ready()
        product=self.product.copy({'company_id':self.company2.id})
        self.denied(lambda:i.write({'product_id':product.id}))
        self.denied(lambda:c.write({'company_id':self.company2.id}))

    def test_t06_section_codes(self):
        c=self.contract();self.section(c,' s1 ')
        with mute_logger('odoo.sql_db'):
            self.denied(lambda:self.section(c,'\uff33\uff11'))

    def test_t07_item(self):
        c,i=self.ready()
        self.assertEqual(i.contract_id,c)
        self.assertEqual(i.company_id,c.company_id)

    def test_t08_item_codes(self):
        c,i=self.ready()
        with mute_logger('odoo.sql_db'):
            self.denied(lambda:self.item(c,i.section_id,code=' i1 '))

    def test_t09_numeric(self):
        c,i=self.ready()
        for vals in ({'quantity':0},{'quantity':-1},{'quantity':0.001},{'quantity':float('nan')},
                     {'quantity':float('inf')},{'unit_rate':-0.0001},{'unit_rate':float('inf')},{'unit_rate':float('nan')}):
            with mute_logger('odoo.sql_db'):
                self.denied(lambda:i.write(vals))
        i.write({'unit_rate':0});self.assertEqual(i.amount,0)

    def test_t10_uom_product(self):
        c,i=self.ready()
        self.denied(lambda:i.write({'uom_id':self.hour.id}))
        self.product.sale_ok=False
        self.denied(c.action_submit)

    def test_t11_totals(self):
        c,i=self.ready();second=self.item(c,i.section_id,code='I2',quantity=3,unit_rate=1.005)
        self.assertEqual(c.original_amount,i.amount+second.amount)
        self.assertEqual(i.section_id.subtotal,c.original_amount)
        separate=self.section(c,'S2');third=self.item(c,separate,code='I3',quantity=4,unit_rate=3)
        self.assertEqual(separate.subtotal,third.amount)
        self.assertEqual(i.section_id.subtotal,i.amount+second.amount)
        third.unlink();second.unlink();self.assertEqual(c.original_amount,i.amount)

    def test_t12_currency_rounding(self):
        c=self.contract(currency_id=self.currency.id);i=self.item(c,quantity=3,unit_rate=0.335)
        self.assertAlmostEqual(i.amount,1.005,places=3)
        self.assertEqual(c.original_amount,c.currency_id.round(3*0.335))

    def test_t13_empty_submission(self):
        self.denied(lambda:self.contract().action_submit())

    def test_t14_workflow(self):
        c,i=self.ready();active=self.approve(c)
        self.assertEqual(active.state,'active')
        self.assertEqual(active.approved_by_id,self.users['manager']);self.assertTrue(active.approved_at)

    def test_t15_unauthorized_approval(self):
        c,i=self.ready();c.action_submit();self.denied(c.action_approve)
        for role in ('viewer','engineer','billing'):
            self.denied(c.with_user(self.users[role]).action_approve)

    def test_t16_invalid_transition(self):
        c,i=self.ready();self.denied(c.with_user(self.users['manager']).action_approve)
        self.approve(c);self.denied(c.action_cancel);self.denied(c.action_submit)

    def test_t17_return_reason(self):
        c,i=self.ready();c.action_submit();manager=c.with_user(self.users['manager'])
        self.denied(manager.action_return)
        manager.review_reason='Check quantities';manager.action_return()
        self.assertEqual(c.state,'draft');i.quantity=4

    def test_t18_snapshot(self):
        c,i=self.ready();c=self.approve(c);e=c.evidence_ids.filtered(lambda e:e.operation=='approval')
        data=json.loads(e.snapshot)
        self.assertEqual(data['items'][0]['baseline_item_id'],i.id)
        self.assertEqual(data['total'],c.original_amount)
        self.assertEqual(e.digest,hashlib.sha256(e.snapshot.encode()).hexdigest())
        self.assertEqual(data['currency']['rounding'],c.currency_id.rounding)

    def test_t19_contract_lock(self):
        c,i=self.ready();self.approve(c)
        for vals in ({'name':'Changed'},{'partner_id':self.partner.id},{'active':False},{'currency_id':self.currency.id}):
            self.denied(lambda:c.sudo().write(vals))

    def test_t20_item_lock(self):
        c,i=self.ready();self.approve(c)
        self.denied(lambda:i.write({'quantity':3}));self.denied(i.unlink)
        self.denied(lambda:self.item(c,i.section_id,code='I2'))
        self.denied(lambda:i.section_id.write({'name':'Changed'}));self.denied(lambda:self.section(c,'S2'))

    def test_t21_one2many(self):
        c,i=self.ready();c.action_submit()
        self.denied(lambda:c.write({'item_ids':[Command.update(i.id,{'quantity':5})]}))
        self.denied(lambda:i.section_id.write({'item_ids':[Command.unlink(i.id)]}))
        self.denied(lambda:i.with_context(boq_internal=True,skip_lock=True).write({'quantity':5}))

    def test_t22_technical_fields(self):
        c,i=self.ready()
        for vals in ({'state':'active'},{'approved_by_id':self.users['manager'].id},{'original_amount':1},{'reference':'Forged'}):
            self.denied(lambda:c.write(vals))
        self.denied(lambda:i.write({'amount':100}));self.denied(lambda:self.contract(state='active'))
        self.denied(lambda:self.model('contract').with_context(default_state='active').create({
            'name':'Forged','partner_id':self.partner.id,'project_id':self.project.id,
            'contract_date':'2026-01-01','start_date':'2026-01-02','expected_end_date':'2026-12-31'}))

    def test_t23_reparent(self):
        c,i=self.ready();other=self.contract();section=self.section(other)
        self.denied(lambda:i.write({'contract_id':other.id,'section_id':section.id}))
        self.denied(lambda:i.write({'section_id':section.id}))
        self.denied(lambda:i.section_id.write({'contract_id':other.id}))

    def test_t24_duplicate(self):
        c,i=self.ready();self.approve(c);copy=c.copy()
        self.assertEqual(copy.state,'draft');self.assertNotEqual(copy.reference,c.reference)
        self.assertEqual(len(copy.item_ids),1);self.assertNotEqual(copy.item_ids.id,i.id)
        self.assertFalse(copy.approved_by_id);self.assertFalse(copy.approved_at)
        self.assertFalse(copy.evidence_ids.filtered(lambda e:e.operation=='approval'))
        self.denied(lambda:c.copy({'state':'active'}));self.denied(lambda:i.copy({'contract_id':c.id}))

    def test_t25_delete(self):
        c,i=self.ready();self.denied(c.unlink);self.approve(c);self.denied(c.unlink)

    def test_t26_readonly_roles(self):
        c,i=self.ready()
        for role in ('viewer','engineer','billing'):
            user=self.users[role]
            self.assertEqual(c.with_user(user).read(['name'])[0]['name'],c.name)
            self.denied(lambda:c.with_user(user).write({'name':'X'}))
            self.denied(lambda:i.with_user(user).write({'quantity':5}))
            self.denied(lambda:self.model('section',role).create({'contract_id':c.id,'code':'X','name':'X'}))
            self.denied(c.with_user(user).unlink);self.denied(c.with_user(user).action_submit)

    def test_t27_surveyor(self):
        c,i=self.ready();i.quantity=5;c.name='Edited';c.action_submit()
        self.denied(lambda:i.write({'unit_rate':20}))
        self.denied(lambda:c.write({'assigned_user_ids':[Command.clear()]}))
        self.denied(lambda:self.model('contract','manager').create({'name':'No create'}))

    def test_t28_company_isolation(self):
        c,i=self.ready();user=self.users['viewer']
        self.denied(lambda:c.with_user(user).with_context(allowed_company_ids=[self.company2.id]).read(['name']))
        foreign=new_test_user(self.env,context={'no_reset_password':True},login='gt097_foreign',groups='base.group_user,'+P+'group_admin',
            company_id=self.company2.id,company_ids=[Command.set([self.company2.id])])
        self.assertFalse(self.env['gt.boq.contract'].with_user(foreign).search([('id','=',c.id)]))
        self.denied(lambda:i.with_user(foreign).read(['name']))

    def test_t29_assignment(self):
        c,i=self.ready()
        for model,record in (('contract',c),('item',i),('section',i.section_id),('evidence',c.evidence_ids)):
            unauthorized=self.env['gt.boq.'+model].with_user(self.outsider)
            self.assertFalse(unauthorized.search([('id','in',record.ids)]))
            self.denied(lambda:record.with_user(self.outsider).read())
        self.denied(c.with_user(self.outsider).action_submit)
        self.denied(lambda:i.with_user(self.outsider).write({'quantity':5}));self.denied(c.with_user(self.outsider).unlink)

    def test_t30_attachments(self):
        c,i=self.ready()
        attachment=self.env['ir.attachment'].with_user(self.users['surveyor']).create({
            'name':'BOQ Evidence','raw':b'proof','res_model':c._name,'res_id':c.id})
        self.assertEqual(attachment.with_user(self.users['viewer']).raw.content,b'proof')
        self.denied(lambda:attachment.with_user(self.outsider).read(['raw']))
        self.denied(lambda:attachment.write({'public':True}))
        self.denied(lambda:self.env['ir.binary'].with_user(self.outsider)._find_record(res_id=attachment.id,field='raw'))
        found=self.env['ir.binary'].with_user(self.users['viewer'])._find_record(res_id=attachment.id,field='raw')
        self.assertEqual(found.id,attachment.id)
        self.approve(c);self.denied(lambda:attachment.write({'raw':b'changed'}))
        self.denied(lambda:attachment.write({'res_model':False,'res_id':0}));self.denied(attachment.unlink)

    def test_t31_audit(self):
        c,i=self.ready();self.approve(c);e=c.evidence_ids
        self.assertEqual(set(e.mapped('operation')),{'created','under_review','approval'})
        self.denied(lambda:e.sudo().write({'reason':'Tamper'}));self.denied(e.sudo().unlink)
        self.denied(lambda:self.env['gt.boq.evidence'].sudo().create({'contract_id':c.id}))

    def test_t34_rollback(self):
        c,i=self.ready();c.action_submit();manager=c.with_user(self.users['manager']);before=len(c.evidence_ids)
        self.denied(manager.action_approve)
        self.assertEqual(c.state,'under_review');self.assertEqual(len(c.evidence_ids),before);self.assertFalse(c.approved_at)

    def test_t35_historical_master_data(self):
        c,i=self.ready();self.approve(c);e=c.evidence_ids.filtered(lambda e:e.operation=='approval');before=e.snapshot
        self.partner.name='Renamed customer';self.product.name='Renamed service';self.unit.name='Renamed unit'
        e.invalidate_recordset();self.assertEqual(e.snapshot,before)
        self.assertEqual(json.loads(before)['customer']['name'],'GT097 Customer')

    def test_ui_contract(self):
        c,i=self.ready()
        for role,user in self.users.items():
            model=self.env['gt.boq.contract'].with_user(user)
            for kind in ('list','form','search'):
                result=model.get_view(view_type=kind);arch=etree.fromstring(result['arch']);self.assertEqual(arch.tag,kind)
                if kind=='form':
                    names=set(arch.xpath('//button[@type="object"]/@name'))
                    self.assertEqual('action_approve' in names,role in ('manager','admin'))
                    self.assertEqual('action_submit' in names,role in ('surveyor','admin'))
            for kind in ('list','form','search'):
                self.env['gt.boq.item'].with_user(user).get_view(view_type=kind)
            visible=self.env['ir.ui.menu'].with_user(user)._visible_menu_ids()
            self.assertEqual(self.env.ref(P+'menu_configuration').id in visible,role=='admin')
        fields=self.model('item').fields_get()
        self.assertEqual(fields['amount']['currency_field'],'currency_id')
        self.assertIn('contract_id',fields['section_id']['domain']);self.assertTrue(fields['product_id']['required'])
        i._onchange_product();self.assertEqual(i.uom_id,self.product.uom_id)
        self.assertEqual(c.action_items()['domain'],[('contract_id','=',c.id)])
        plain=new_test_user(self.env,context={'no_reset_password':True},login='gt097_plain',groups='base.group_user')
        self.denied(lambda:c.with_user(plain).read(['name']))
        self.denied(lambda:c.with_user(self.env.ref('base.public_user')).read(['name']))
