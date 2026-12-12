# Copyright 2026 Golok Technology. License OPL-1.
import json
from odoo import api, fields, models, Command
from odoo.exceptions import AccessError, UserError, ValidationError

from .boq import PREFIX, role
from .ledger import digest
from .measurement import canonical
from .proposal import inputs

PENDING = ('submitted', 'internal_approved', 'awaiting_client')


def lock(contracts):
    contracts._lock()
    contracts.project_id.check_access('read')
    for c in contracts:
        if not c.active or c.state != 'active' or not c.current_revision_id or c.commercial_issue:
            raise ValidationError('Select an active contract with reconciled commercial history.')
    contracts.sudo()._touch_boq()


class ApprovalLog(models.Model):
    _name = 'gt.boq.approval.log'
    _inherit = 'gt.boq.frozen'
    _description = 'Commercial review evidence'
    _order = 'id desc'

    variation_id = fields.Many2one('gt.boq.variation', index=True, ondelete='restrict')
    operation = fields.Char(required=True)
    actor_id = fields.Many2one('res.users', required=True, ondelete='restrict')
    actor_role = fields.Char(required=True)
    occurred_at = fields.Datetime(default=fields.Datetime.now, required=True)
    proposal_version = fields.Integer()
    proposal_digest = fields.Char()
    previous_state = fields.Char()
    new_state = fields.Char()
    reason = fields.Text()
    snapshot = fields.Text()
    revision_id = fields.Many2one('gt.boq.revision', ondelete='restrict')


class Client(models.Model):
    _name = 'gt.boq.client'
    _description = 'Explicit contract approval permission'
    _rec_name = 'user_id'

    contract_id = fields.Many2one('gt.boq.contract', required=True, ondelete='restrict', index=True,
                                  domain="[('state','=','active')]")
    company_id = fields.Many2one(related='contract_id.company_id', store=True)
    user_id = fields.Many2one('res.users', required=True, ondelete='restrict', index=True,
                              domain="[('share','=',True), ('active','=',True)]")
    partner_id = fields.Many2one('res.partner', readonly=True, ondelete='restrict')
    permitted = fields.Boolean(default=True, readonly=True)
    _unique_grant = models.Constraint('UNIQUE(contract_id,user_id)', 'Permission already exists. Use grant or revoke.')

    def _eligible(self):
        self.ensure_one()
        c, u = self.contract_id, self.user_id
        p = u.partner_id
        return (self.permitted and c.active and c.state == 'active' and u.active and u.share and
                u._is_portal() and not u._is_internal() and p == self.partner_id and p.active and
                p.commercial_partner_id == c.partner_id.commercial_partner_id and
                (not p.company_id or p.company_id == c.company_id) and c.company_id in u.company_ids)

    def _audit(self):
        for grant in self:
            if grant.permitted and not grant.sudo()._eligible():
                raise ValidationError('Select an active portal user belonging to the contract customer and company.')
            self.env['gt.boq.approval.log']._insert(dict(contract_id=grant.contract_id.id,
                operation='grant' if grant.permitted else 'revoke', actor_id=self.env.uid, actor_role='manager',
                snapshot=canonical(dict(user=grant.user_id.id, contact=grant.partner_id.id))))

    @api.model_create_multi
    def create(self, vals_list):
        role(self.env, 'manager')
        prepared = []
        for vals in vals_list:
            inputs(self, vals, {'user_id', 'contract_id'})
            vals = {**self.default_get(['contract_id']), **vals}
            u = self.env['res.users'].browse(vals['user_id'])
            u.check_access('read')
            prepared.append(dict(vals, partner_id=u.partner_id.id, permitted=True))
        lock(self.env['gt.boq.contract'].browse(sorted({v['contract_id'] for v in prepared})))
        grants = super().create(prepared)
        grants._audit()
        return grants

    def _permission(self, value):
        role(self.env, 'manager')
        self.check_access('write')
        lock(self.contract_id)
        self.invalidate_recordset()
        changed = self.filtered(lambda r: r.permitted != value)
        super(Client, changed).write({'permitted': value})
        changed._audit()
        return True

    def action_revoke(self):
        return self._permission(False)

    def action_grant(self):
        return self._permission(True)

    def write(self, vals):
        raise AccessError('Use the explicit permission actions.')

    def unlink(self):
        raise AccessError('Revoke the permission to preserve its history.')

    def copy(self, default=None):
        raise AccessError('Grant client permission explicitly.')

    @api.model
    def _portal_contracts(self):
        # Portal has no commercial ACL. Scope the elevated lookup to this
        # authenticated user and recheck the exact user/contact pair each time.
        u = self.env.user
        if not u._is_portal() or u._is_internal() or not u.active:
            return []
        grants = self.sudo().with_context({}).search([('user_id', '=', u.id), ('permitted', '=', True)])
        return grants.filtered(lambda g: g._eligible()).contract_id.ids


class Variation(models.Model):
    _name = 'gt.boq.variation'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _description = 'Construction variation order'
    _order = 'id desc'
    _rec_name = 'reference'
    _inputs = {'contract_id', 'name', 'description', 'variation_date', 'change_reason',
               'line_ids', 'internal_ids', 'shared_ids'}
    _review = {'review_notes', 'decision_reason'}

    name = fields.Char(required=True, string='Title')
    reference = fields.Char(required=True, readonly=True, index=True, default='New')
    contract_id = fields.Many2one('gt.boq.contract', required=True, ondelete='restrict', index=True,
                                 domain="[('state','=','active'), ('active','=',True)]")
    company_id = fields.Many2one(related='contract_id.company_id', store=True, index=True)
    project_id = fields.Many2one(related='contract_id.project_id')
    partner_id = fields.Many2one(related='contract_id.partner_id')
    currency_id = fields.Many2one(related='contract_id.currency_id', store=True)
    variation_date = fields.Date(required=True, default=fields.Date.context_today)
    description = fields.Text()
    change_reason = fields.Text(required=True)
    requested_by_id = fields.Many2one('res.users', readonly=True, required=True, ondelete='restrict',
                                      default=lambda self: self.env.user)
    responsible_user_id = fields.Many2one(related='contract_id.manager_id')
    state = fields.Selection([(k, k.replace('_', ' ').title()) for k in
        ('draft', *PENDING, 'approved', 'rejected', 'cancelled')], default='draft', readonly=True, required=True, index=True)
    stale = fields.Boolean(readonly=True)
    line_ids = fields.One2many('gt.boq.variation.line', 'variation_id')
    internal_ids = fields.Many2many('ir.attachment', 'gt_boq_internal_file_rel', string='Internal evidence')
    shared_ids = fields.Many2many('ir.attachment', 'gt_boq_shared_file_rel', string='Client evidence')
    base_revision_id = fields.Many2one('gt.boq.revision', readonly=True, ondelete='restrict')
    approved_revision_id = fields.Many2one('gt.boq.revision', readonly=True, ondelete='restrict')
    proposal_version = fields.Integer(readonly=True)
    proposal_digest = fields.Char(readonly=True)
    proposal_snapshot = fields.Text(readonly=True)
    approval_snapshot = fields.Text(readonly=True)
    submitted_at = fields.Datetime(readonly=True)
    submitted_by_id = fields.Many2one('res.users', readonly=True, ondelete='restrict')
    internal_approved_by_id = fields.Many2one('res.users', readonly=True, ondelete='restrict')
    internal_approved_at = fields.Datetime(readonly=True)
    client_approver_id = fields.Many2one('res.users', readonly=True, ondelete='restrict')
    client_approved_at = fields.Datetime(readonly=True)
    client_approval_reference = fields.Char(readonly=True)
    client_approval_comment = fields.Text(readonly=True)
    decision_reason = fields.Text()
    rejection_reason = fields.Text(readonly=True)
    review_notes = fields.Text()
    log_ids = fields.One2many('gt.boq.approval.log', 'variation_id', readonly=True,
                             groups=PREFIX + 'group_manager,' + PREFIX + 'group_surveyor')
    original_contract_amount = fields.Monetary(related='contract_id.original_amount')
    current_contract_amount = fields.Monetary(compute='_totals')
    addition_amount = fields.Monetary(compute='_totals')
    deduction_amount = fields.Monetary(compute='_totals')
    net_variation_amount = fields.Monetary(compute='_totals')
    proposed_contract_amount = fields.Monetary(compute='_totals')
    mail_ids = fields.Many2many('mail.mail', readonly=True, groups=PREFIX + 'group_manager')
    queue_status = fields.Char(compute='_queue', groups=PREFIX + 'group_manager')
    _reference_unique = models.Constraint('UNIQUE(company_id,reference)', 'Duplicate variation number.')
    _revision_unique = models.Constraint('UNIQUE(approved_revision_id)', 'Duplicate approved revision.')

    @api.depends('mail_ids.state')
    def _queue(self):
        for v in self:
            v.queue_status = ', '.join(v.sudo().mail_ids.mapped('state'))

    @api.depends('line_ids.financial_impact', 'contract_id.current_revision_id', 'base_revision_id')
    def _totals(self):
        for v in self:
            current = (v.base_revision_id or v.contract_id.current_revision_id).revised_contract_amount
            impacts = v.line_ids.mapped('financial_impact')
            rounded = v.currency_id.round if v.currency_id else float
            v.current_contract_amount = current
            v.addition_amount = rounded(sum(x for x in impacts if x > 0))
            v.deduction_amount = rounded(sum(x for x in impacts if x < 0))
            v.net_variation_amount = rounded(sum(impacts))
            v.proposed_contract_amount = rounded(current + v.net_variation_amount)

    def _lock(self):
        self.check_access('write')
        lock(self.contract_id)
        self.invalidate_recordset()
        self.check_access('write')
        self.line_ids.invalidate_recordset()
        self.line_ids.selection_ids.invalidate_recordset()

    def _draft(self):
        role(self.env, 'surveyor')
        self._lock()
        if any(v.state != 'draft' or v.requested_by_id != self.env.user for v in self):
            raise AccessError('Only the preparer may edit this draft.')

    def _reviewed_file(self, file_id):
        return any(file_id in [f['id'] for f in json.loads(log.snapshot)['files']]
                   for log in self.sudo().log_ids if log.operation == 'submitted')

    def _files(self):
        files = self.internal_ids | self.shared_ids
        files.check_access('read')
        if self.internal_ids & self.shared_ids or any(a.res_model != self._name or a.res_id != self.id or
                a.type != 'binary' or not a.checksum or a.public or a.access_token or a.res_field for a in files):
            raise ValidationError('Use separate private files uploaded to this proposal.')
        return [dict(id=a.id, name=a.name, checksum=a.checksum, shared=a in self.shared_ids) for a in files.sorted('id')]

    def _record(self, operation, previous=None, reason=None, snapshot=None, actor_role=None):
        self.ensure_one()
        self.env['gt.boq.approval.log']._insert(dict(contract_id=self.contract_id.id, variation_id=self.id,
            operation=operation, actor_id=self.env.uid, actor_role=actor_role or (
                'client' if self.env.user.share else 'surveyor' if self.requested_by_id == self.env.user else 'manager'),
            proposal_version=self.proposal_version, proposal_digest=self.proposal_digest,
            previous_state=previous or self.state, new_state=self.state, reason=reason,
            snapshot=snapshot or self.proposal_snapshot, revision_id=self.approved_revision_id.id))

    def _activity(self, title, preparer=False):
        self.ensure_one()
        v = self.sudo()
        existing = v.activity_ids.filtered(lambda a: a.automated and (a.summary or '').startswith('BOQ variation / '))
        if not title:
            existing.unlink()
            return
        c = v.contract_id
        candidates = v.requested_by_id if preparer else c.manager_id | c.assigned_user_ids
        users = candidates.filtered(lambda u: u.active and not u.share and
            u.has_group(PREFIX + ('group_surveyor' if preparer else 'group_manager')) and
            (title != 'Internal review required' or u != v.requested_by_id) and
            v.with_user(u).with_company(c.company_id).has_access('read'))
        if not users:
            raise ValidationError('Assign an eligible reviewer to this contract.')
        summary = 'BOQ variation / ' + title
        user = users[:1]
        existing.filtered(lambda a: a.user_id != user or a.summary != summary).unlink()
        if not existing.exists():
            v.activity_schedule('mail.mail_activity_data_todo', summary=summary, user_id=user.id)

    def _move(self, state, title=None, reason=None, **values):
        previous = self.state
        super(Variation, self).write(dict(values, state=state))
        self._record(state, previous, reason, self.approval_snapshot or self.proposal_snapshot)
        self._activity(title, state == 'draft')
        return True

    @api.model_create_multi
    def create(self, vals_list):
        role(self.env, 'surveyor')
        prepared = []
        for vals in vals_list:
            inputs(self, vals, self._inputs)
            prepared.append({**self.default_get(['contract_id', 'line_ids', 'name']), **vals})
        contracts = self.env['gt.boq.contract'].browse(sorted({v['contract_id'] for v in prepared}))
        lock(contracts)
        contracts.company_id.sorted('id').lock_for_update()
        for vals in prepared:
            c = contracts.browse(vals['contract_id'])
            seq = self.env['ir.sequence'].sudo().with_context({}).search([
                ('company_id', '=', c.company_id.id), ('code', '=', self._name)], limit=1)
            if not seq:
                seq = seq.create(dict(company_id=c.company_id.id, code=self._name,
                    name='Construction variations', prefix=f'VO/{c.company_id.id}/', padding=6))
            vals.update(reference=seq._next(), requested_by_id=self.env.uid, state='draft', proposal_version=0)
        records = super(Variation, self.with_context({k: v for k, v in self.env.context.items()
            if not k.startswith('default_')})).create(prepared)
        for v in records:
            v._files()
            v._record('created')
        return records

    def write(self, vals):
        if set(vals) <= self._review:
            role(self.env, 'manager')
            self._lock()
            if any(v.state not in PENDING or ('review_notes' in vals and v.state != 'submitted') for v in self):
                raise AccessError('Review input is closed.')
        else:
            inputs(self, vals, self._inputs - {'contract_id'})
            self._draft()
        result = super().write(vals)
        for v in self:
            v._files()
        return result

    def unlink(self):
        raise AccessError('Cancel the proposal to retain review history.')

    def copy(self, default=None):
        self.ensure_one()
        self.check_access('read')
        if self.state != 'rejected' or default:
            raise UserError('Only rejected proposals can be recreated without overrides.')
        lines = []
        for l in self.line_ids:
            values = {k: l[k].id if l._fields[k].type == 'many2one' else l[k]
                      for k in l._inputs - {'variation_id', 'selection_ids'}}
            values['selection_ids'] = [Command.create(dict(tranche_id=s.tranche_id.id, quantity=s.quantity))
                                       for s in l.selection_ids]
            lines.append(Command.create(values))
        return self.create(dict(contract_id=self.contract_id.id, change_reason=self.change_reason, name=self.name,
                                description=self.description, line_ids=lines))

    def action_recreate(self):
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.copy().id, 'view_mode': 'form'}

    def _proposal(self, version):
        c = self.contract_id
        if not self.line_ids or not self.name.strip() or not self.change_reason.strip():
            raise ValidationError('Enter a title, reason and proposed changes.')
        self.line_ids._check_links()
        self.line_ids.work_item_id._reconcile()
        codes = set(c.work_item_ids.mapped('code'))
        sections = {s.code: s.name for s in c.section_ids}
        sections.update({i.section_code: i.section_name for i in c.work_item_ids})
        lines = []
        for line in self.line_ids:
            identity = line._identity()
            if line.change_type == 'new':
                if identity['code'] in codes:
                    raise ValidationError('Work code is already reserved.')
                codes.add(identity['code'])
                if sections.setdefault(identity['section_code'], identity['section_name']) != identity['section_name']:
                    raise ValidationError('Section name must match its existing code.')
            quote = line._quote()
            lines.append(dict(quote, id=line.id, identity=identity, work=line.work_item_id.id,
                kind=line.change_type, quantity=line.proposed_quantity, rate=line.proposed_unit_rate,
                justification=line.justification, evidence=line.evidence_reference))
        impacts = [l['financial_impact'] for l in lines]
        rounded = c.currency_id.round
        current = c.current_revision_id.revised_contract_amount
        return canonical(dict(version=version, variation=self.id, reference=self.reference, title=self.name,
            description=self.description, reason=self.change_reason, date=str(self.variation_date),
            contract=c.id, company=c.company_id.id, customer=c.partner_id.id, currency=c.currency_id.id,
            rounding=c.currency_id.rounding, revision=c.current_revision_id.id, files=self._files(), lines=lines,
            original=c.original_amount, current=current, additions=rounded(sum(x for x in impacts if x > 0)),
            deductions=rounded(sum(x for x in impacts if x < 0)), net=rounded(sum(impacts)),
            proposed=rounded(current + sum(impacts))))

    def _fresh(self):
        if self.stale or self.contract_id.current_revision_id != self.base_revision_id or (
                digest(self._proposal(self.proposal_version)) != self.proposal_digest):
            raise UserError('Commercial terms changed. Return to draft for fresh review.')

    def _manager(self, states):
        self.ensure_one()
        role(self.env, 'manager')
        self._lock()
        if self.state not in states:
            raise UserError('This action is no longer available.')

    def action_submit(self):
        self.ensure_one()
        self._draft()
        version = self.proposal_version + 1
        snapshot = self._proposal(version)
        return self._move('submitted', 'Internal review required', proposal_version=version, stale=False,
            submitted_at=fields.Datetime.now(), submitted_by_id=self.env.uid, proposal_digest=digest(snapshot),
            proposal_snapshot=snapshot, base_revision_id=self.contract_id.current_revision_id.id)

    def action_internal(self):
        self._manager(['submitted'])
        if self.requested_by_id == self.env.user:
            raise AccessError('A different manager must review the proposal.')
        if not (self.review_notes or '').strip():
            raise ValidationError('Record your review of the financial impact and evidence.')
        self._fresh()
        return self._move('internal_approved', 'Send for client approval', self.review_notes,
                          internal_approved_by_id=self.env.uid, internal_approved_at=fields.Datetime.now())

    def action_return(self):
        self._manager(PENDING)
        if not (self.decision_reason or '').strip():
            raise ValidationError('Enter a return reason.')
        self._record('returned', reason=self.decision_reason)
        return self._move('draft', 'Returned for revision', self.decision_reason, proposal_snapshot=False,
            proposal_digest=False, base_revision_id=False, submitted_by_id=False, submitted_at=False, stale=False,
            internal_approved_by_id=False, internal_approved_at=False, review_notes=False, decision_reason=False)

    def action_reject(self):
        self._manager(['submitted'])
        if not (self.decision_reason or '').strip():
            raise ValidationError('Enter a rejection reason.')
        return self._move('rejected', reason=self.decision_reason, rejection_reason=self.decision_reason)

    def action_cancel(self):
        if self.state == 'draft':
            self._draft()
        else:
            self._manager(PENDING)
        return self._move('cancelled', reason=self.decision_reason)

    def action_send(self):
        self._manager(['internal_approved'])
        self._fresh()
        self._move('awaiting_client', 'Pending client approval')
        return self._notify_clients()

    def action_resend(self):
        self._manager(['awaiting_client'])
        self._fresh()
        return self._notify_clients()

    def _notify_clients(self, template_name='client_mail'):
        clients = self.contract_id.sudo().client_ids.filtered(lambda g: g._eligible() and g.partner_id.email)
        if not clients:
            raise ValidationError('Grant permission to an active client contact with email.')
        template = self.env.ref(PREFIX + template_name).sudo()
        for grant in clients:
            mail = template.send_mail(self.id, force_send=False, raise_exception=True,
                email_values={'email_to': grant.partner_id.email, 'auto_delete': False})
            super(Variation, self.sudo()).write({'mail_ids': [Command.link(mail)]})
            self._record('queued', reason=f'Contact {grant.partner_id.id}, queue {mail}')
        return True

    @api.model
    def _portal_records(self, target=None):
        ids = self.env['gt.boq.client']._portal_contracts()
        domain = [('contract_id', 'in', ids), ('state', 'in', ['awaiting_client', 'approved', 'rejected']),
                  '|', ('state', '!=', 'rejected'), ('client_approver_id', '!=', False)]
        if target is not None:
            domain.append(('id', '=', target))
        return self.sudo().with_context({}).search(domain)

    def _client_decide(self, version, fingerprint, decision, confirm='', comment='', reference=''):
        self.ensure_one()
        with self.env.cr.savepoint():
            if self.contract_id.id not in self.env['gt.boq.client']._portal_contracts():
                raise AccessError('Permission denied.')
            self._lock()
            self.env['gt.boq.client'].invalidate_model()
            if self.contract_id.id not in self.env['gt.boq.client']._portal_contracts():
                raise AccessError('Permission denied.')
            if (self.state != 'awaiting_client' or str(self.proposal_version) != version or
                    self.proposal_digest != fingerprint or self.stale):
                raise UserError('The proposal is no longer available for this decision.')
            if decision == 'reject':
                if len(comment.strip()) < 3:
                    raise ValidationError('Enter a reason for rejection.')
                return self._move('rejected', 'Client rejected proposal', comment, rejection_reason=comment,
                                  client_approver_id=self.env.uid)
            if decision != 'approve' or confirm != 'yes':
                raise ValidationError('Confirm the complete proposal.')
            self._fresh()
            revision = self._apply()
            evidence = canonical(dict(client=self.env.uid, partner=self.env.user.partner_id.id,
                at=str(revision.approved_at), reference=reference, comment=comment,
                revision=revision.id, digest=self.proposal_digest, proposal=json.loads(self.proposal_snapshot)))
            self._move('approved', 'Review for future certification', client_approver_id=self.env.uid,
                client_approved_at=revision.approved_at, client_approval_reference=reference,
                client_approval_comment=comment, approved_revision_id=revision.id, approval_snapshot=evidence)
            self._record('revision')
            self.contract_id._stale()
            return True

    def _apply(self):
        c = self.contract_id
        revision = c._new_revision(self)
        ledger = self.env['gt.boq.allocation.event']
        rows = []
        affected = self.env['gt.boq.work.item']
        for entry in json.loads(self.proposal_snapshot)['lines']:
            i = affected.browse(entry['work'])
            kind = entry['kind']
            if kind == 'new':
                data = entry['identity']
                i = affected._insert(dict(contract_id=c.id, revision_id=revision.id, code=data['code'],
                    name=data['name'], description=data['description'], section_code=data['section_code'],
                    section_name=data['section_name'], quantity=data['quantity'], product_id=data['product']['id'],
                    uom_id=data['uom']['id'], identity_snapshot=canonical(data)))
            for tranche, qty in entry['cuts']:
                rows.append(dict(work_item_id=i.id, tranche_id=tranche, authorization=-qty,
                                 kind='replace' if kind == 'rate' else 'reduce'))
            if kind in ('new', 'rate', 'increase'):
                t = self.env['gt.boq.rate.tranche']._insert(dict(work_item_id=i.id, contract_id=c.id,
                    revision_id=revision.id, quantity=entry['quantity'], rate=entry['rate']))
                rows.append(dict(work_item_id=i.id, tranche_id=t.id, authorization=t.quantity, kind='authorize'))
            affected |= i
        prefix = f'R{revision.id}'
        ledger._append(revision, prefix, rows)
        self._record('schedule', snapshot=canonical(rows))
        filled = ledger._refill(affected, revision, prefix)
        if filled:
            self._record('excess', snapshot=canonical(filled.ids))
        affected._reconcile()
        revision._seal()
        for sheet in filled.source_id.measurement_id:
            if not any(sheet.line_ids.work_item_id.mapped('excess_quantity')):
                sheet._activities()
        return revision


class ReviewChanges(models.Model):
    _inherit = 'gt.boq.contract'

    def _stale(self, items=None, omissions_only=False):
        domain = [('contract_id', '=', self.id), ('state', 'in', PENDING), ('stale', '=', False)]
        if items is not None:
            lines = [('work_item_id', 'in', items.ids)]
            if omissions_only:
                lines.append(('change_type', '=', 'omit'))
            domain.append(('line_ids', 'any', lines))
        for v in self.env['gt.boq.variation'].sudo().search(domain):
            super(Variation, v).write({'stale': True})
            v._record('stale')
            v._activity('Stale proposal requires review')


