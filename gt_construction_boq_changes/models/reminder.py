# Copyright 2026 Golok Technology. License OPL-1.
import logging
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import ValidationError, UserError
from .boq import PREFIX

_logger = logging.getLogger(__name__)
# model, current state, default calendar days
RULES = {
    'Verification': ('measurement','submitted',3),
    'Measurement approval': ('measurement','verified',3),
    'Variation approval': ('variation','submitted',3),
    'Client follow-up': ('variation','awaiting_client',7),
    'Certificate approval': ('certificate','submitted',3),
    'Unbilled certificate': ('certificate','approved',7),
    'Draft invoice': ('billing.allocation','draft',7),
    'Credit disposition': ('billing.allocation','posted',3),
    'Billing exception': ('billing.exception',None,1),
}


class FollowUp(models.Model):
    _inherit = 'gt.boq.variation'

    sent_at = fields.Datetime(compute='_follow_up')
    waiting_days = fields.Integer(compute='_follow_up')
    last_reminder = fields.Datetime(compute='_follow_up')
    contacts = fields.Char(compute='_contacts', groups=PREFIX+'group_manager')

    def _contacts(self):
        for v in self:
            v.contacts = ', '.join(v.contract_id.sudo().client_ids.filtered(
                lambda g:g._eligible()).partner_id.mapped('name'))

    @api.depends('proposal_version','log_ids')
    def _follow_up(self):
        for v in self:
            logs = v.sudo().log_ids.filtered(lambda l:l.proposal_version==v.proposal_version)
            v.sent_at = logs.filtered(lambda l:l.operation=='awaiting_client')[:1].occurred_at
            v.last_reminder = logs.filtered(lambda l:l.operation=='reminder').sorted('id',reverse=True)[:1].occurred_at
            v.waiting_days = (fields.Date.today()-v.sent_at.date()).days if v.sent_at else 0

    def action_resend(self):
        # Keep the original dispatch action for companies without a schedule.
        self.ensure_one()
        self.check_access('read')
        scheduled = self.env['gt.boq.reminder'].sudo().search_count([
            ('company_id','=',self.company_id.id),('category','=','Client follow-up')])
        if scheduled:
            return self.action_remind_current()
        return super().action_resend()

    def action_remind_current(self):
        return self.action_client_reminder(self.env.context.get('review_version'))

    def action_client_reminder(self, version):
        self._manager(['awaiting_client'])
        if version != self.proposal_version:
            raise UserError('Reload the current proposal.')
        rule = self.env['gt.boq.reminder'].sudo().search([
            ('company_id','=',self.company_id.id),('category','=','Client follow-up')])
        return self._queue_reminder(rule)

    def _queue_reminder(self, rule):
        self._fresh()
        if self.state!='awaiting_client' or not self.sent_at or self.waiting_days < (rule.days if rule else 7) or (
                self.last_reminder and (fields.Date.today()-self.last_reminder.date()).days < (rule.repeat if rule else 7)):
            raise UserError('The current proposal is not due for another reminder.')
        self._notify_clients('client_reminder')
        self._record('reminder', actor_role='scheduler' if self.env.is_superuser() else 'manager')
        return True


class Reminder(models.Model):
    _name = 'gt.boq.reminder'
    _description = 'Construction review schedule'
    _inherit = 'mail.thread'
    _rec_name = 'category'

    company_id = fields.Many2one('res.company', required=True, default=lambda s:s.env.company, tracking=True)
    category = fields.Selection([(k,k) for k in RULES], required=True, tracking=True)
    enabled = fields.Boolean(default=True, tracking=True)
    days = fields.Integer(default=3, required=True, tracking=True)
    repeat = fields.Integer(default=7, required=True, tracking=True)
    fallback_id = fields.Many2one('res.users', tracking=True)
    escalation_id = fields.Many2one('res.users', tracking=True)
    email_clients = fields.Boolean(string='Automatically email authorized clients', tracking=True)
    cursor_id = fields.Integer(readonly=True)
    result = fields.Char(readonly=True)
    _unique = models.Constraint('UNIQUE(company_id,category)', 'One schedule per company and category.')

    @api.onchange('category')
    def _threshold(self):
        if self.category:
            self.days = RULES[self.category][2]
            self.email_clients = False

    @api.constrains('company_id','category','days','repeat','fallback_id','escalation_id','email_clients')
    def _validate_rule(self):
        for r in self:
            if (r.company_id not in self.env.companies or not 0<=r.days<=3650 or not 1<=r.repeat<=3650 or
                (r.email_clients and r.category!='Client follow-up') or any(
                    u.share or not u.active or r.company_id not in u.company_ids for u in r.fallback_id|r.escalation_id)):
                raise ValidationError('Check company, active internal recipients and calendar days (repeat 1–3650).')

    @api.model
    def _cron_reviews(self):
        if not self.env.is_superuser():
            raise UserError('Use the scheduled action.')
        for rule in self.search([('enabled','=',True)]):
            self.env.cr.execute('SELECT id FROM gt_boq_reminder WHERE id=%s FOR UPDATE SKIP LOCKED',[rule.id])
            if not self.env.cr.fetchone():
                continue
            rule = rule.with_company(rule.company_id).with_context(allowed_company_ids=[rule.company_id.id],tz='UTC')
            name,state,_ = RULES[rule.category]
            domain = [('company_id','=',rule.company_id.id),('id','>',rule.cursor_id)]
            domain += [('state','=',state)] if state else [('resolved','=',False)]
            if name=='billing.allocation':
                domain.append(('source_id','!=' if state=='posted' else '=',False))
            batch = rule.env['gt.boq.'+name].search(domain,limit=100,order='id')
            failed = updated = 0
            for record in batch:
                try:
                    with self.env.cr.savepoint():
                        result = rule._review(record)
                        if result == 'unassigned':
                            failed += 1
                        else:
                            updated += int(bool(result))
                except Exception:
                    failed += 1
                    _logger.exception('BOQ scheduler rule %s failed on record %s',rule.id,record.id)
            rule.write(dict(cursor_id=batch[-1].id if len(batch)==100 else 0,
                result=f'{fields.Datetime.now()} UTC · {len(batch)} checked · {updated} updated · {failed} errors'))

    def _review(self, r):
        c = r.contract_id
        c.lock_for_update()
        r.invalidate_recordset()
        name,state,_ = RULES[self.category]
        if r.company_id != self.company_id or (state and r.state!=state):
            return
        target, group, excluded = r,'manager',False
        if name=='measurement':
            prefix = 'BOQ measurement: '
            if state=='submitted':
                group, start = 'surveyor', r.submitted_at
            else:
                excluded,start = r.prepared_by_id,r.verified_at
        elif name=='variation':
            if r.stale:
                return
            r._fresh()
            prefix = 'BOQ variation / '
            excluded,start = r.requested_by_id,r.sent_at if state=='awaiting_client' else r.submitted_at
        elif name=='certificate':
            if state=='submitted':
                prefix,excluded,start = 'BOQ review / ',r.prepared_by_id,r.submitted_at
            else:
                if not any(l.available_amount>0 for l in r.line_ids):
                    return
                group,prefix = 'billing','BOQ unbilled / '
                start = max([r.approved_at]+[e.occurred_at for e in r.history_ids if e.operation in ('release','cancel')])
        elif name=='billing.allocation':
            target = c
            if state=='draft':
                if r != r.move_id.boq_allocation_ids[:1]:
                    return
                group,prefix,start = 'billing',f'BOQ move {r.move_id.id} / ',r.create_date
            else:
                if r.disposition not in ('pending','review','dispute'):
                    return
                prefix = f'BOQ credit {r.id} / '
                start = r.history_ids.filtered(lambda e:e.operation=='posted')[:1].occurred_at
        else:
            if r.resolved:
                return
            target,prefix,start = c,'BOQ integrity / ',r.create_date
        today = fields.Date.today()
        age = (today-start.date()).days-self.days
        if age<0:
            return
        tasks = target.activity_ids.filtered(lambda a:a.automated and (a.summary or '').startswith(prefix))
        candidates = (self.escalation_id if age>=self.repeat else self.env['res.users'])
        candidates |= tasks.user_id | c.manager_id | c.assigned_user_ids | self.fallback_id
        users = candidates.filtered(lambda u:u.active and not u.share and u!=excluded and
            self.company_id in u.company_ids and u.has_group(PREFIX+'group_'+group) and
            target.with_user(u).has_access('read') and r.with_user(u).has_access('read') and
            (group!='billing' or u.has_group('account.group_account_invoice')))
        if not users:
            tasks.unlink()
            _logger.warning('BOQ schedule %s lacks an authorized recipient',self.id)
            return 'unassigned'
        user = users[0]
        due = today-timedelta(days=age%self.repeat)
        marker = f'BOQ scheduled review · {self.category} · {due} UTC'
        changed = False
        if not tasks:
            tasks = target.activity_schedule('mail.mail_activity_data_todo',user_id=user.id,summary=prefix+self.category)
        if marker not in str(tasks[0].note) or tasks[0].user_id!=user:
            tasks[0].write(dict(user_id=user.id,date_deadline=due,note=marker))
            tasks[1:].unlink()
            target.message_post(body=marker, subtype_xmlid='mail.mt_note')
            changed = True
        if self.email_clients and state=='awaiting_client' and (
                not r.last_reminder or (today-r.last_reminder.date()).days>=self.repeat):
            r._queue_reminder(self)
            changed = True
        return changed

