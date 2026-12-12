# Copyright 2026 Golok Technology. License OPL-1.
import logging
import os
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from odoo import api, Command, SUPERUSER_ID
from odoo.tests import HttpCase, tagged, TransactionCase
from .common import P
from . import test_phase3, test_phase4, test_measurement_concurrency

_logger = logging.getLogger(__name__)


@tagged('post_install','-at_install')
class TestControl(test_phase3.VariationCase, HttpCase):
    wiz = test_phase4.TestFinance.wiz
    prepare = test_phase4.TestFinance.prepare
    certify = test_phase4.TestFinance.certify
    bill = test_phase4.TestFinance.bill
    page = test_phase3.TestPortal.page
    http_approve = test_phase3.TestPortal.http_approve

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.journal = test_phase4.setup_chart(cls.env)
        cls.users['billing'].group_ids += cls.env.ref('account.group_account_invoice')

    def dashboard(self, user='manager', **filters):
        return self.model('contract',user).control_center({'id':str(self.c.id),**filters})

    def render(self, kind, doc):
        report = self.env['ir.actions.report'].with_user(self.users['manager'])
        ref = P+'pdf_'+kind
        tick = perf_counter()
        content = report._render_qweb_html(ref,doc.ids)[0]
        self.assertIn(self.c.reference.encode(),content)
        if os.getenv('GT097_RENDER')=='1':
            pdf,typ = report.with_context(force_report_rendering=True)._render_qweb_pdf(ref,doc.ids)
            self.assertEqual(typ,'pdf')
            self.assertTrue(pdf.startswith(b'%PDF'))
            (Path(__file__).resolve().parents[1]/'.test'/('p5_'+kind+'.pdf')).write_bytes(pdf)
        _logger.info('P5 report %s %.3fs',kind,perf_counter()-tick)
        return content

    def test_filters(self):
        self.setup_contract()
        for user in self.users:
            data = self.dashboard(user,company_id=str(self.company.id),project_id=str(self.project.id),
                partner_id=str(self.partner.id),manager_id=str(self.users['manager'].id),state='active')
            self.assertEqual(data['count'],1)
            self.assertEqual(bool(data['metrics']),user in ('admin','manager','billing'))
        for user in (self.client,self.other,self.outsider,self.env.ref('base.public_user')):
            self.denied(lambda:self.c.with_user(user).control_center({'id':str(self.c.id)}))
            self.denied(lambda:self.env['ir.actions.report'].with_user(user)._render_qweb_html(P+'pdf_summary',self.c.ids))
        self.denied(lambda:self.dashboard(company_id=str(self.company2.id)))
        self.denied(lambda:self.dashboard(bogus='test'))
        self.denied(lambda:self.model('contract','viewer').control_center(drill='Billing integrity · contracts'))
        action = self.model('contract','manager').control_center({'id':str(self.c.id)},drill='Active contracts')
        self.assertEqual(self.env[action['res_model']].search(action['domain']),self.c)
        self.contract(currency_id=self.currency.id)
        self.assertFalse(self.dashboard(id='')['metrics'])
        self.assertEqual(self.dashboard(id='',currency_id=str(self.currency.id))['metrics'][-1]['value'],'Not applicable')

    def test_company_boundaries(self):
        self.setup_contract()
        manager = self.users['admin']
        manager.company_ids = [Command.link(self.company2.id)]
        project = self.project.copy(dict(company_id=self.company2.id))
        other = self.model('contract','admin').with_company(self.company2).create(dict(
            company_id=self.company2.id,project_id=project.id,partner_id=self.partner.id,name='Other site',
            contract_date='2026-01-01',start_date='2026-01-02',expected_end_date='2026-12-31'))
        self.denied(lambda:self.dashboard(id=str(other.id)))
        self.denied(lambda:self.env['ir.actions.report'].with_user(self.users['manager'])._render_qweb_html(
            P+'pdf_original',[self.c.id,other.id]))
        self.assertEqual(other.with_context(allowed_company_ids=self.company2.ids).control_center()['count'],1)
        multi = other.with_context(allowed_company_ids=[self.company.id,self.company2.id])
        self.assertEqual(len(multi.control_center({'id':str(other.id)})['rows']),1)
        self.assertEqual(multi.control_center({'id':str(self.c.id)})['rows'][0]['ref'],self.c.reference)

    def test_reminders(self):
        self.setup_contract()
        rules = self.model('reminder','admin')
        self.denied(lambda:rules.create(dict(category='Verification',days=-1)))
        self.denied(lambda:rules.create(dict(category='Verification',repeat=0)))
        self.denied(lambda:rules.create(dict(category='Verification',company_id=self.company2.id)))
        self.denied(lambda:rules.create(dict(category='Verification',fallback_id=self.client.id)))
        rules.create(dict(category='Verification',days=0))
        rule = rules.create(dict(category='Client follow-up',days=0))
        m = self.measurement(self.c,self.i,1)
        m.action_submit()
        v = self.send(self.draft())
        before = len(v.sudo().mail_ids)
        for _ in range(2):
            rules.sudo()._cron_reviews()
        self.assertEqual(len(v.sudo().mail_ids),before)
        self.assertEqual(len(v.activity_ids),1)
        self.assertIn('scheduled review',str(v.activity_ids.note))
        self.assertIn('scheduled review',str(m.sudo().activity_ids[:1].note))
        rule.email_clients = True
        self.denied(lambda:v.action_client_reminder(999))
        for _ in range(2):
            rules.sudo()._cron_reviews()
        self.assertEqual(len(v.sudo().mail_ids),before+1,rule.result)
        self.assertEqual(v.state,'awaiting_client')
        self.decide(v)
        self.denied(lambda:v.action_client_reminder(v.proposal_version))
        self.assertFalse(v.activity_ids.filtered(lambda a:'scheduled review' in str(a.note)))

    def test_integrity(self):
        test_phase4.TestFinance.test_integrity_rollback(self)
        data = self.dashboard()
        self.assertEqual(data['warning'],1)
        self.assertFalse(any(m['key']=='available_amount' for m in data['metrics']))
        self.assertIn('Reconciliation required',data['rows'][0]['reason'])

    def test_review_lifecycle(self):
        self.setup_contract()
        rules = self.model('reminder','admin')
        rules.create([dict(category=k,days=0) for k in (
            'Measurement approval','Variation approval','Certificate approval',
            'Unbilled certificate','Draft invoice','Credit disposition')])
        def check(record, prefix):
            for _ in range(2):
                rules.sudo()._cron_reviews()
            matches = record.sudo().activity_ids.filtered(lambda a:(a.summary or '').startswith(prefix))
            self.assertEqual(len(matches),1)
            self.assertIn('scheduled review',str(matches.note))
            return matches
        sheet = self.verify_measurement(self.measurement(self.c,self.i,50))
        task = check(sheet,'BOQ measurement: ')
        manual = sheet.sudo().activity_schedule('mail.mail_activity_data_todo',summary='Manual visit',
            user_id=self.users['manager'].id)
        self.approve_measurement(sheet,verified=True)
        self.assertFalse(task.exists())
        self.assertTrue(manual.exists())
        v = self.draft()
        v.action_submit()
        check(v,'BOQ variation / ')
        cert = self.prepare((sheet.line_ids.allocation_ids,50))
        cert.action_submit()
        review = check(cert,'BOQ review / ')
        self.wiz('approved',certificate_id=cert.id).action_confirm()
        self.assertFalse(review.exists())
        unbilled = check(cert,'BOQ unbilled / ')
        invoice = self.bill((cert.line_ids,50))
        self.assertFalse(unbilled.exists())
        posting = check(self.c,f'BOQ move {invoice.id} / ')
        invoice.action_post()
        self.assertFalse(posting.exists())
        credit = self.bill((cert.line_ids,1),source=invoice)
        credit.action_post()
        a = credit.boq_allocation_ids
        decision = check(self.c,f'BOQ credit {a.id} / ')
        self.wiz('release',allocation_id=a.id).action_confirm()
        self.assertFalse(decision.exists())
        check(cert,'BOQ unbilled / ')

    def test_cron_and_staleness(self):
        self.setup_contract()
        v = self.send(self.draft())
        self.accept()
        self.assertTrue(v.stale)
        count = len(v.sudo().mail_ids)
        self.model('reminder','admin').create(dict(category='Client follow-up',days=0,email_clients=True))
        start = perf_counter()
        self.assertIs(self.env.ref(P+'cron_reviews').method_direct_trigger(),True)
        _logger.info('P5 scheduled action %.3fs',perf_counter()-start)
        self.assertEqual(len(v.sudo().mail_ids),count)
        self.denied(lambda:v.action_client_reminder(v.proposal_version))

    def test_failure_retry(self):
        self.setup_contract()
        v = self.send(self.draft())
        rule = self.model('reminder','admin').create(dict(
            category='Client follow-up',days=0,email_clients=True))
        before = v.sudo().mail_ids
        with patch.object(type(v),'_notify_clients',side_effect=RuntimeError('Simulated queue failure')), \
             self.assertLogs('odoo.addons.gt_construction_boq_changes.models.reminder',level='ERROR'):
            rule.sudo()._cron_reviews()
        self.assertIn('1 errors',rule.result)
        self.assertFalse(v.last_reminder)
        self.assertEqual(v.sudo().mail_ids,before)
        rule.sudo()._cron_reviews()
        self.assertTrue(v.last_reminder)
        self.assertEqual(len(v.sudo().mail_ids-before),1)
        self.assertEqual(v.state,'awaiting_client')

    def test_reversal_consumes_credit(self):
        self.setup_contract()
        e = self.measure(10).line_ids.allocation_ids
        l = self.certify((e,10)).line_ids
        inv = self.bill((l,10))
        inv.action_post()
        credit = self.bill((l,10),source=inv)
        credit.action_post()
        a = credit.boq_allocation_ids
        self.wiz('review',allocation_id=a.id).action_confirm()
        self.assertEqual(l.held_amount,l.amount)
        res = self.wiz('reverse',segment_id=l.id).action_confirm()
        rev = self.model('certificate','manager').browse(res['res_id'])
        rev.action_submit()
        self.wiz('approved','admin',certificate_id=rev.id).action_confirm()
        self.assertEqual(a.disposition,'consumed')
        self.assertEqual((l.held_amount,l.available_amount,e.held),(0,0,10))
        self.denied(self.wiz('release',allocation_id=a.id).action_confirm)
        self.assertFalse(self.dashboard()['warning'])

    def test_scenario(self):
        self.setup_contract(unit=self.env.ref('uom.product_uom_cubic_meter'))
        initial = self.c.current_revision_id
        m,n = self.measure(350),self.measure(180)
        self.assertEqual(self.w.excess_quantity,30)
        self.render('excess',self.c)
        v = self.send(self.draft())
        self.assertEqual(self.c.pending_additions,350000)
        self.authenticate(self.client.login,self.client.login)
        self.http_approve(v)
        self.assertEqual((self.w.authorized_quantity,self.w.remaining_quantity),(550,20))
        self.http_approve(self.send(self.draft('rate',20,7500,[(self.w.tranche_ids[-1],20)])))
        first = self.certify((m.line_ids.allocation_ids,350))
        a,b = n.line_ids.allocation_ids.filtered('allocated')
        second = self.certify((a,100),(b,20))
        l = first.line_ids
        inv = self.bill((l,200))
        inv.action_post()
        draft = self.bill((l,100))
        credit = self.bill((l,20),source=inv)
        credit.action_post()
        keys = 'original_amount approved_net revised_amount allocated_value unmeasured uncertified_allocated certified_amount posted_amount credited_amount net_amount reserved_amount held_amount available_amount'.split()
        values,bad = self.c.with_user(self.users['manager'])._balances_now()
        self.assertFalse(bad)
        self.assertEqual([values[k] for k in keys],[3250000,360000,3610000,3460000,150000,395000,3065000,
            1300000,130000,1170000,650000,130000,1115000])
        data = self.dashboard()
        self.assertFalse(data['warning'])
        self.assertEqual(data['measurements'],2)
        self.assertEqual(data['metrics'],self.dashboard(end='2000-01-01')['metrics'])
        self.assertEqual(self.dashboard(end='2000-01-01')['measurements'],0)
        compare = self.model('compare','manager').create(dict(contract_id=self.c.id,before_id=initial.id,
            after_id=self.c.current_revision_id.id))
        for kind,doc in [('original',self.c),('revised',self.c),('history',initial),('comparison',compare),
                         ('measurement',n),('variation',v),('certificate',second),('running',self.c),
                         ('unbilled',self.c),('summary',self.c)]:
            with self.subTest(kind=kind):
                content = self.render(kind,doc)
                if kind in ('running','unbilled','summary'):
                    self.assertIn(b'1,115,000',content)
        self.wiz('release',allocation_id=credit.boq_allocation_ids.id).action_confirm()
        self.assertIn('1,245,000',str(self.dashboard()['metrics']))
        draft.button_cancel()
        self.assertIn('1,895,000',str(self.dashboard()['metrics']))
        self.assertEqual(self.c.held_amount,0)
        self.assertEqual(self.c.reserved_amount,0)

    def test_client_print(self):
        self.setup_contract()
        v = self.send(self.draft())
        link = f'/my/construction-variations/{v.id}/print/{v.proposal_version}'
        self.authenticate(self.other.login,self.other.login)
        self.assertEqual(self.url_open(link).status_code,404)
        self.authenticate(self.client.login,self.client.login)
        self.assertEqual(self.url_open(link+'2').status_code,404)
        if os.getenv('GT097_RENDER')=='1':
            response = self.url_open(link,timeout=180)
            self.assertEqual(response.status_code,200)
            self.assertTrue(response.content.startswith(b'%PDF'))
            (Path(__file__).resolve().parents[1]/'.test'/'p5_client.pdf').write_bytes(response.content)
        self.grant.action_revoke()
        self.assertEqual(self.url_open(link).status_code,404)

    def test_direct_routes(self):
        self.setup_contract()
        for user in (self.users['viewer'],self.outsider):
            self.authenticate(user.login,user.login)
            for kind in ('html','pdf'):
                result = self.url_open(f'/report/{kind}/{P}print_summary/{self.c.id}',timeout=120)
                self.assertNotIn(b'Net posted billing',result.content)
                self.assertFalse(result.content.startswith(b'%PDF'))
                self.assertGreaterEqual(result.status_code,400)

    def test_historical_print(self):
        self.setup_contract()
        manager = self.users['manager']
        report = self.env['ir.actions.report'].with_user(manager)
        def items(kind,doc):
            return report._statement(kind,kind,doc.with_user(manager))['tables']
        rev = self.c.current_revision_id
        m = self.measure(500)
        cert = self.certify((m.line_ids.allocation_ids,50))
        docs = [('original',self.c),('history',rev),('measurement',m),('certificate',cert)]
        snapshot = [items(*pair) for pair in docs]
        self.accept()
        self.bill((cert.line_ids,50)).action_post()
        self.assertEqual([items(*pair) for pair in docs],snapshot)
        wizard = self.model('compare','manager').create(dict(contract_id=self.c.id,
            before_id=self.c.current_revision_id.id,after_id=rev.id))
        self.denied(lambda:items('comparison',wizard))

    def test_print_variants(self):
        self.company.logo = False
        self.partner.name = 'North District Concrete and Infrastructure Development Partnership ' * 3
        draft = self.contract(currency_id=self.currency.id)
        self.item(draft,unit_rate=0)
        self.setup_contract()
        v = self.send(self.draft('rate',20,6000,[(self.w.tranche_ids,20)]))
        self.decide(v)
        self.assertEqual(v.net_variation_amount,-10000)
        report = self.env['ir.actions.report'].with_user(self.users['manager'])
        for kind,doc,key,expected in [('original',draft,'draft',b'DRAFT'),
                                     ('variation',v,'negative',b'10,000')]:
            ref = P+'pdf_'+kind
            self.assertIn(expected,report._render_qweb_html(ref,doc.ids)[0])
            if os.getenv('GT097_RENDER')=='1':
                pdf,typ = report.with_context(force_report_rendering=True)._render_qweb_pdf(ref,doc.ids)
                self.assertEqual(typ,'pdf')
                self.assertTrue(pdf.startswith(b'%PDF'))
                (Path(__file__).resolve().parents[1]/'.test'/('p5_'+key+'.pdf')).write_bytes(pdf)

    def test_long_boq(self):
        self.c = self.contract(currency_id=self.currency.id)
        section = self.section(self.c)
        self.model('item').create([dict(contract_id=self.c.id,section_id=section.id,code=f'C{n:03}',
            product_id=self.product.id,uom_id=self.unit.id,name='Concrete work',
            description='Concrete for foundation and retaining wall. '*4,quantity=5,unit_rate=10.125)
            for n in range(42)])
        self.approve(self.c)
        report = self.env['ir.actions.report'].with_user(self.users['manager'])
        if os.getenv('GT097_RENDER')=='1':
            pdf,typ = report.with_context(force_report_rendering=True)._render_qweb_pdf(P+'pdf_original',self.c.ids)
            self.assertEqual(typ,'pdf')
            (Path(__file__).resolve().parents[1]/'.test'/'p5_long.pdf').write_bytes(pdf)
        content = report._render_qweb_html(P+'pdf_original',self.c.ids)[0]
        self.assertIn(b'C041',content)

    def test_contract_views(self):
        for user in self.users:
            model = self.model('contract',user)
            for typ in ('list','form','search'):
                self.assertIn('arch',model.get_view(view_type=typ))
        for model,view in [('variation','follow_list'),('reminder','rule_list'),('reminder','rule_form')]:
            self.assertIn('arch',self.model(model,'admin').get_view(self.env.ref(P+view).id,view.split('_')[1]))
        self.denied(lambda:self.model('reminder','manager').search([]))

    def test_workflow_browser(self):
        """Use isolated Chromium sessions with Odoo's rollback-only test cursor."""
        if not os.getenv('GT097_HEADLESS'):
            self.skipTest('Requires opt-in headless Chromium and Playwright.')
        from odoo.tests.common import TEST_CURSOR_COOKIE_NAME, flushing_cursor
        from playwright.sync_api import sync_playwright

        base = self.base_url()
        evidence = Path(__file__).resolve().parents[1]/'.test'
        evidence.mkdir(exist_ok=True)

        def visit(user, action, record=None):
            self.authenticate(user.login, user.login)
            url = '/odoo/action-%s' % self.env.ref(P+action).id if not action.startswith('/') else action
            if record:
                url += '/%s' % record.id
            _logger.info('P5 UI %s %s', user.login, url)
            context = browser.new_context(viewport={'width': 1560, 'height': 1050})
            context.add_cookies([dict(name=k, value=v, url=base) for k,v in (
                ('session_id',self.session.sid), (TEST_CURSOR_COOKIE_NAME,self.http_request_key))])
            page = context.new_page()
            page.set_default_timeout(120000)
            page.goto(base+url, wait_until='domcontentloaded')
            return page

        def capture(page, subject, selector='.o_form_view'):
            page.locator(selector).first.wait_for()
            page.evaluate('document.fonts.ready')
            page.screenshot(path=evidence / ('p6_' + subject + '.png'), animations='disabled')

        def finish(page):
            page.context.close()
            self._wait_remaining_requests()
            self.env.invalidate_all()

        def click(page, name):
            with page.expect_response(lambda r: '/call_button/' in r.url) as rpc:
                page.locator('button[name="%s"]:visible' % name).first.click()
            data = rpc.value.json()
            self.assertNotIn('error',data)
            finish(page)
            return data['result']

        manager = self.users['manager']
        self.partner.name = 'Northbank Development'
        self.project.name = 'Riverside Offices'
        self.product.name = 'Structural concrete'
        for role, user in self.users.items():
            user.name = role.title()
        self.client.name = 'Client Representative'
        self.setup_contract(unit=self.env.ref('uom.product_uom_cubic_meter'), name='North Wing Foundations')
        m = self.measurement(self.c,self.i,530)
        self.verify_measurement(m)
        rule = self.model('reminder','admin').create(dict(category='Measurement approval',days=0))
        rule.sudo()._cron_reviews()
        m.with_user(manager).write(dict(approval_reference='Checked', review_notes='Checked quantities',
                                        excess_acknowledged=True))
        with sync_playwright() as pw, self.allow_requests(), flushing_cursor(self.cr):
            browser = pw.chromium.launch(headless=True)
            page = visit(self.users['admin'], 'rules_action', rule)
            capture(page, 'reminder')
            finish(page)
            page = visit(manager, 'action_contracts', self.c)
            capture(page, 'original')
            page.get_by_text('Approval Evidence', exact=True).first.click()
            capture(page, 'baseline')
            page.locator('button[name=action_measurements]:visible').first.click()
            page.locator('.o_list_view').first.wait_for()
            finish(page)
            page = visit(manager,'action_measurements',m)
            page.get_by_text('BOQ measurement:',exact=False).first.wait_for()
            capture(page, 'measurement')
            click(page,'action_approve')
            self.assertEqual(m.state,'approved')
            self.assertEqual(self.w.excess_quantity, 30)
            page = visit(manager, 'action_live_excess')
            capture(page, 'excess', '.o_data_row')
            finish(page)
            v = self.internal(self.draft())
            page = visit(manager, 'action_variations', v)
            capture(page, 'variation')
            page.get_by_text('Financial Summary', exact=True).first.click()
            capture(page, 'impact')
            click(page, 'action_send')
            self.assertEqual(v.state,'awaiting_client')
            page = visit(self.client,'/my/construction-variations/%s' % v.id)
            capture(page, 'portal', 'input[name=confirm]')
            with page.expect_response(lambda r: '/print/' in r.url) as report:
                page.get_by_text('Download variation PDF').click()
            self.assertEqual(report.value.status,200)
            self.assertIn('application/pdf',report.value.headers['content-type'])
            page.locator('input[name=confirm]').check()
            with page.expect_response(lambda r: r.url.endswith('/decision')) as decision:
                page.locator('button[value=approve]').click()
            self.assertEqual(decision.value.status,303)
            finish(page)
            self.assertEqual(v.state,'approved')
            page = visit(manager, 'action_revisions', self.c.current_revision_id)
            capture(page, 'revision')
            page.locator('button[name=action_compare]').first.click()
            capture(page, 'compare', '.modal:visible')
            finish(page)
            cert = self.prepare((m.line_ids.allocation_ids.filtered(lambda a: a.allocated == 500),50))
            click(visit(self.users['surveyor'],'fin_all',cert),'action_submit')
            self.assertEqual(cert.state,'submitted')
            self.wiz('approved',certificate_id=cert.id).action_confirm()
            page = visit(self.users['billing'], 'fin_unbilled')
            capture(page, 'unbilled', '.o_data_row')
            finish(page)
            page = visit(self.users['billing'],'fin_all',cert)
            capture(page, 'certificate')
            page.locator('button[name="%s"]' % self.env.ref(P+'fin_invoice').id).first.click()
            modal = page.locator('.modal:visible').last
            modal.locator('[name=journal_id] input').fill(self.journal.name)
            modal.locator('[role=option]:not(.o_loading)').filter(has_text=self.journal.name).first.click()
            page.screenshot(path=evidence/'p5_invoice_wizard.png')
            with page.expect_response(lambda r:'/call_button/gt.boq.finance.wizard/action_load' in r.url) as load:
                modal.locator('button[name=action_load]').click()
            self.assertNotIn('error',load.value.json())
            cell = modal.locator('td[name=quantity]').first
            cell.click()
            cell.locator('input').fill('20')
            cell.locator('input').press('Tab')
            modal.locator('[name=confirmed] input').check()
            capture(page, 'wizard', '.modal:visible')
            result = click(page,'action_confirm')
            inv = self.env['account.move'].with_user(self.users['billing']).browse(result['res_id'])
            page = visit(self.users['billing'], 'fin_drafts', inv)
            capture(page, 'invoice')
            click(page,'action_post')
            self.assertEqual(inv.state,'posted')
            credit = self.bill((cert.line_ids,10),source=inv)
            click(visit(self.users['billing'],'fin_credits',credit),'action_post')
            self.assertEqual(credit.state,'posted')
            page = visit(manager,'center')
            capture(page, 'dashboard', '.o_boq_center article details')
            page.locator('.o_boq_center section article').filter(has_text='Credit decisions').first.scroll_into_view_if_needed()
            capture(page, 'exceptions', '.o_boq_center')
            page.locator('.o_boq_center section article').filter(
                has_text='Credit decisions').first.locator('button').click()
            page.get_by_text('Release for Rebilling',exact=True).first.click()
            modal = page.locator('.modal:visible').last
            modal.locator('[name=reference] input').fill('Checked')
            modal.locator('[name=evidence] textarea').first.fill('Confirmed entitlement')
            modal.locator('[name=confirmed] input').check()
            capture(page, 'disposition', '.modal:visible')
            click(page,'action_confirm')
            self.assertEqual(self.c.held_amount,0)
            page = visit(manager,'center')
            page.set_viewport_size({'width': 1024, 'height': 768})
            root = page.locator('.o_boq_center')
            root.locator('article details').first.wait_for(state='attached')
            self.assertTrue(root.evaluate('e => e.scrollWidth <= e.clientWidth + 2'))
            page.screenshot(path=evidence/'p5_tablet.png')
            search = root.locator('input[type=search]')
            search.fill('NO_MATCH_097')
            search.press('Tab')
            root.get_by_text('No accessible contracts',exact=False).wait_for()
            root.get_by_text('Reset filters',exact=True).click()
            root.locator('article button.btn-link').first.click()
            page.locator('.o_form_view').first.wait_for()
            finish(page)
            browser.close()

    def test_headless(self):
        if not os.getenv('GT097_HEADLESS'):
            self.skipTest('Enable GT097_HEADLESS for isolated Chromium tests.')
        from base64 import b64decode
        from odoo.tests.common import ChromeBrowser

        original = ChromeBrowser._wait_code_ok

        def capture(browser, *args, **kwargs):
            result = original(browser,*args,**kwargs)
            frame = browser.take_screenshot('boq_center_').result(timeout=30)
            (Path(__file__).resolve().parents[1]/'.test'/'p5_dashboard.png').write_bytes(b64decode(frame['data']))
            return result

        self.setup_contract()
        with patch.object(ChromeBrowser,'_wait_code_ok',capture):
            self.browser_js('/odoo/action-%s'%self.env.ref(P+'center').id, """
            const root = document.querySelector('.o_boq_center');
            if (!root.innerText.includes('Available to invoice') || !root.querySelector('article details')) {
                throw new Error('Missing current contract data');
            }
            if (root.scrollWidth > root.clientWidth + 2) throw new Error('Horizontal overflow');
            console.log('test successful');
            """, ready="Boolean(document.querySelector('.o_boq_center article details'))", login=self.users['manager'].login, timeout=180)


@tagged('post_install','-at_install')
class TestBalanceChanges(test_phase3.VariationCase):
    """Exercise successive refreshes in the same transaction and ORM cache."""
    wiz = test_phase4.TestFinance.wiz
    prepare = test_phase4.TestFinance.prepare
    certify = test_phase4.TestFinance.certify
    bill = test_phase4.TestFinance.bill

    def test_refresh_and_counts(self):
        self.journal = test_phase4.setup_chart(self.env)
        self.users['billing'].group_ids += self.env.ref('account.group_account_invoice')
        self.setup_contract()
        manager = self.model('contract','manager')
        filters = {'id':str(self.c.id)}

        def check(expected, counts):
            response = manager.control_center(filters)
            self.assertEqual(response['warning'],0)
            values = {m['key']:m['value'] for m in response['metrics']}
            self.assertEqual(len(values),len(response['metrics']))
            from odoo.tools import format_amount
            for name,value in expected.items():
                self.assertEqual(values[name],format_amount(manager.env,value,self.c.currency_id))
            cards = {x['label']:x['count'] for x in response['cards']}
            for name,count in counts.items():
                self.assertEqual(cards[name],count)
                action = manager.control_center(filters,drill=name)
                self.assertEqual(manager.env[action['res_model']].search_count(action['domain']),count)

        sheet = self.measure(100)
        v = self.send(self.draft())
        check({'revised_amount':3250000,'pending_additions':350000},{'Client review':1})
        self.decide(v)
        check({'revised_amount':3600000,'pending_additions':0},{'Client review':0})
        line = self.certify((sheet.line_ids.allocation_ids,50)).line_ids
        ready = 'Available for billing · certificates'
        check({'certified_amount':325000,'available_amount':325000},{ready:1})
        invoice = self.bill((line,50))
        check({'reserved_amount':325000,'available_amount':0},{ready:0})
        invoice.action_post()
        check({'reserved_amount':0,'net_amount':325000},{ready:0})
        credit = self.bill((line,10),source=invoice)
        credit.action_post()
        check({'held_amount':65000,'net_amount':260000},{'Credit decisions · allocations':1})
        self.wiz('release',allocation_id=credit.boq_allocation_ids.id).action_confirm()
        check({'available_amount':65000},{'Credit decisions · allocations':0,ready:1})

    def test_report_refresh_and_roles(self):
        self.journal = test_phase4.setup_chart(self.env)
        self.users['billing'].group_ids += self.env.ref('account.group_account_invoice')
        self.setup_contract()
        initial = self.c.current_revision_id
        sheet = self.measure(350)
        second = self.measure(180)
        self.accept()
        self.accept('rate',20,7500,[(self.w.tranche_ids[-1],20)])
        cert = self.certify((sheet.line_ids.allocation_ids,350))
        a,b = second.line_ids.allocation_ids.filtered('allocated')
        self.certify((a,100),(b,20))
        invoice = self.bill((cert.line_ids,200))
        invoice.action_post()
        draft = self.bill((cert.line_ids,100))
        credit = self.bill((cert.line_ids,20),source=invoice)
        credit.action_post()
        report = self.env['ir.actions.report'].with_user(self.users['manager'])
        def approved_tables():
            return [report._statement(k,k,r.with_user(self.users['manager']))['tables']
                    for k,r in [('original',self.c),('history',initial)]]
        frozen = approved_tables()
        def check(amount):
            for kind in ('summary','running','unbilled'):
                ref = P+'pdf_'+kind
                for who in ('manager','billing','admin'):
                    html = report.with_user(self.users[who])._render_qweb_html(ref,self.c.ids)[0]
                    self.assertIn(amount,html)
                for user in [self.users[k] for k in ('surveyor','viewer','engineer')]+[
                        self.outsider,self.client,self.other,self.env.ref('base.public_user')]:
                    self.denied(lambda:report.with_user(user)._render_qweb_html(ref,self.c.ids))
            self.assertEqual(frozen,approved_tables())
        check(b'1,115,000')
        self.wiz('release',allocation_id=credit.boq_allocation_ids.id).action_confirm()
        check(b'1,245,000')
        draft.button_cancel()
        check(b'1,895,000')

    def test_recipient_check(self):
        self.setup_contract()
        rule = self.model('reminder','admin').create(dict(category='Variation approval',days=0,
            repeat=1,escalation_id=self.outsider.id))
        v = self.draft()
        v.action_submit()
        self.env.flush_all()
        self.cr.execute("UPDATE gt_boq_variation SET submitted_at = submitted_at - interval '5 days' WHERE id=%s",[v.id])
        self.env.invalidate_all()
        rule.sudo()._cron_reviews()
        self.assertIn('scheduled review',str(v.sudo().activity_ids.note))
        self.assertEqual(v.sudo().activity_ids.user_id,self.users['manager'])
        self.assertFalse(v.with_user(self.outsider).has_access('read'))


@tagged('post_install','-at_install')
class TestReviewLock(TransactionCase):
    independent_cursor = test_measurement_concurrency.TestMeasurementConcurrency.independent_cursor

    def test_review_lock(self):
        uid,cid,_,mid,_ = test_measurement_concurrency.TestMeasurementConcurrency.fixture(self)
        with self.independent_cursor() as a, self.independent_cursor() as b:
            ea,eb = (api.Environment(cr,SUPERUSER_ID,{}) for cr in (a,b))
            rule = ea['gt.boq.reminder'].create(dict(category='Measurement approval',days=0))
            rid = rule.id
            a.commit()
            try:
                ea['gt.boq.reminder']._cron_reviews()
                eb['gt.boq.reminder']._cron_reviews()
                self.assertFalse(eb['gt.boq.reminder'].browse(rid).result)
                b.rollback()
                a.commit()
                eb.invalidate_all()
                eb['gt.boq.reminder']._cron_reviews()
                tasks = eb['gt.boq.measurement'].browse(mid).activity_ids
                self.assertEqual(len(tasks.filtered(lambda t:'scheduled review' in str(t.note))),1)
                b.rollback()
            finally:
                a.rollback()
                ea['gt.boq.reminder'].browse(rid).unlink()
                a.commit()

