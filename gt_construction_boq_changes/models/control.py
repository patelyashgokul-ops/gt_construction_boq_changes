# Copyright 2026 Golok Technology. License OPL-1.
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from odoo import api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import format_amount, format_date, formatLang
from .boq import PREFIX, role
from .variation import PENDING

FILTERS = dict(company_id='Company', project_id='Project', partner_id='Customer',
               manager_id='Manager', currency_id='Currency', state='Status', id='Contract')
LABELS = dict(original_amount='Original approved BOQ', approved_additions='Approved additions',
    approved_deductions='Approved deductions', approved_net='Net approved variations',
    revised_amount='Revised contract', pending_additions='Pending additions · proposed',
    pending_deductions='Pending deductions · proposed', allocated_value='Allocated measurements',
    certified_amount='Net certified', posted_amount='Gross posted invoices',
    credited_amount='Posted credits', net_amount='Net posted billing', reserved_amount='Draft reservations',
    held_amount='Credit hold', available_amount='Available to invoice', unmeasured='Authorized unmeasured',
    uncertified_allocated='Uncertified allocations', eligible='Eligible for certification',
    recertification='Recertification hold')
PAGE = 12
REVIEWS = {
    'Unauthorized excess · items': 'Check site evidence and request additional authority if appropriate.',
    'Client review': 'Check the offered proposal version and follow up with the authorized approver.',
    'Stale proposals': 'Return the proposal for revision before requesting another decision.',
    'Missing client authorization': 'Grant an eligible customer contact permission on the contract.',
    'Certification capacity conflicts': 'Return the certificate and review available allocations.',
    'Recertification holds · lines': 'Review the reversal before releasing work or approving a correction.',
    'Credit decisions · allocations': 'Record a manager disposition against the posted credit.',
    'Billing integrity · contracts': 'Run contract reconciliation and review the source documents before invoicing.',
    'Open billing discrepancies': 'Review the discrepancy and reconcile again after resolving the cause.',
    'Reminder processing errors': 'Check the company schedule, recipients and processing log.',
}


class Control(models.Model):
    _inherit = 'gt.boq.contract'

    def _balances_now(self, linked=None):
        self.ensure_one()
        role(self.env, 'manager', 'billing')
        self.check_access('read')
        cur = self.currency_id
        values = {k: self[k] for k in LABELS if k in self._fields}
        if not any(self.env.user.has_group(PREFIX+'group_'+g) for g in ('manager','surveyor')):
            values.pop('pending_additions')
            values.pop('pending_deductions')
        if not self.approved_at:
            values['original_amount'] = 0
        eligible = 0
        for item in self.work_item_ids:
            raw = sum((Decimal(str(e.certified + e.certifiable)) * Decimal(str(e.rate))
                       for e in item.event_ids if e.tranche_id and e.allocated), Decimal())
            eligible += cur.round(float(raw))
        values.update(unmeasured=cur.round(self.revised_amount-self.allocated_value),
                      eligible=cur.round(eligible-self.certified_amount),
                      recertification=cur.round(self.allocated_value-eligible))
        bad = bool(self.commercial_issue or self.exception_ids.filtered(
            lambda x: not x.resolved and x.name != 'Posted credit awaiting disposition'))
        bad |= bool(cur.compare_amounts(values['original_amount'] + self.approved_net, self.revised_amount)
                    or cur.compare_amounts(self.certified_amount, self.reserved_amount + self.net_amount +
                                           self.held_amount + self.available_amount)
                    or any('exception' in l.status for l in self.segment_ids))
        # Validate only moves owned by this already authorized contract. Managers
        # can see its commercial balances without general accounting access.
        moves = self.env['account.move'].sudo()
        if linked is None:
            moves = moves.search([('boq_contract_id','=',self.id)])
        else:
            moves = linked.get(self.id, moves)
        try:
            (moves | self.sudo().segment_ids.billing_ids.move_id)._check_boq()
            self.sudo().dedication_ids._validate_order()
        except UserError:
            bad = True
        if bad:
            values.pop('available_amount')
        return values, bad

    def _indicators(self, values):
        cur = self.currency_id
        base = values['revised_amount']
        result = []
        for k, val in values.items():
            result.append(dict(key=k, label=LABELS[k], value=format_amount(self.env, val, cur)))
        for k, title in [('certified_amount','Financial certification'), ('net_amount','Financial billing')]:
            pct = formatLang(self.env, 100*values[k]/base, digits=2)+'%' if base else 'Not applicable'
            result.append(dict(key='certification_percent' if k=='certified_amount' else 'billing_percent',
                               label=title, value=pct))
        return result

    @api.model
    def control_center(self, filters=None, page=0, order='reference', drill=None):
        role(self.env, 'viewer')
        filters = {} if filters is None else filters
        if (not isinstance(filters, dict) or set(filters)-set(FILTERS)-{'start','end','query'}
                or type(page) is not int or not 0 <= page <= 1000000 or (drill is not None and not isinstance(drill,str))
                or order not in ('reference','contract_date desc','currency_id','partner_id')
                or any(not isinstance(v,str) or len(v)>120 for v in filters.values())):
            raise UserError('Invalid selection.')
        try:
            start = date.fromisoformat(filters.get('start') or '0001-01-01')
            end = date.fromisoformat(filters.get('end') or '9999-12-31')
            if start > end:
                raise ValueError
        except ValueError:
            raise UserError('Check the activity dates.') from None
        def group(name):
            return self.env.user.has_group(PREFIX+'group_'+name)
        finance = group('manager') or group('billing')
        commercial = group('manager') or group('surveyor')
        site = commercial or group('engineer')
        domain = [('company_id','in',self.env.companies.ids)]
        options = []
        visible = self.search(domain, order='reference')
        statuses = dict(self._fields['state']._description_selection(self.env))
        for key, label in FILTERS.items():
            selected = filters.get(key)
            if key == 'state':
                choices = {s:statuses[s] for s in sorted(set(visible.mapped(key)))}
            else:
                records = visible if key == 'id' else visible.mapped(key)
                if selected and (not selected.isdecimal() or int(selected) not in records.ids):
                    raise AccessError('Unavailable filter.')
                if key == 'id':
                    if filters.get('query'):
                        records = records.filtered_domain(['|',('reference','ilike',filters['query']),
                                                           ('name','ilike',filters['query'])])
                    records = records[:80] | records.browse(int(selected) if selected else [])
                choices = {str(r.id):r.display_name for r in records}
            if selected:
                if selected not in choices:
                    raise AccessError('Unavailable filter.')
                domain.append((key,'=',selected if key=='state' else int(selected)))
            options.append(dict(key=key,label=label,choices=list(choices.items())))
        if filters.get('query'):
            domain += ['|',('reference','ilike',filters['query']),('name','ilike',filters['query'])]
        contracts = self.search(domain, order=order+',id')
        single = len(contracts.currency_id)==1
        money = single and finance
        cur = contracts.currency_id
        cards, actions, months, rows, attention, issues = [], {}, defaultdict(Counter), [], [], []
        totals, problems = Counter(), self.browse()
        def related(model):
            return self.env['gt.boq.'+model].search([('contract_id','in',contracts.ids)])
        def card(title, records, stamp='create_date', amount=None):
            actions[title] = records
            oldest = min(records, key=lambda r: (stamp and r[stamp]) or r.create_date, default=None)
            def parent(r):
                if r._name==self._name:
                    return r
                if r._name=='gt.boq.reminder':
                    return None
                return r.boq_contract_id if r._name=='account.move' else r.contract_id
            owner = oldest and stamp and parent(oldest)
            if title in REVIEWS and records:
                for record in records[:5]:
                    contract = parent(record)
                    detail = record.name if record._name=='gt.boq.billing.exception' else REVIEWS[title]
                    since = record[stamp] or record.create_date
                    document = (f'{record.certificate_id.name} · #{record.id}'
                                if record._name=='gt.boq.billing.allocation' else record.display_name)
                    issues.append(dict(label=title, model=record._name, id=record.id,
                        document=document, reason=detail, date=format_date(self.env,since.date()),
                        contract=contract.reference if contract else record.company_id.name,
                        project=contract.project_id.name if contract else '',
                        manager=contract.manager_id.name if contract else '',
                        status='Integrity alert' if title in ('Billing integrity · contracts','Open billing discrepancies')
                            else 'Review required'))
            cards.append(dict(label=title, count=len(records),
                since=format_date(self.env,((stamp and oldest[stamp]) or oldest.create_date).date()) if oldest else '',
                manager=owner.manager_id.name if owner else '',
                value=format_amount(self.env,sum(records.mapped(amount)),cur) if amount and single and records else ''))
        def period(records, stamp, label, field=None):
            for r in records:
                day = fields.Date.to_date(r[stamp])
                if day and start <= day <= end:
                    months[day.strftime('%Y-%m')][label] += r[field] if field and single else 1
        for state,title in [('active','Active contracts'),('draft','Draft contracts'),('under_review','Contracts awaiting approval')]:
            card(title, contracts.filtered(lambda c:c.state==state))
        flags = defaultdict(list)
        if site:
            sheets = related('measurement')
            card('Verify measurements',sheets.filtered(lambda m:m.state=='submitted'),'submitted_at')
            card('Approve measurements',sheets.filtered(lambda m:m.state=='verified'),'verified_at')
            excess = related('work.item').filtered(lambda w:w.excess_quantity>0)
            card('Unauthorized excess · items',excess)
            for c in excess.contract_id:
                flags[c.id].append('Excess')
            period(sheets.filtered(lambda m:m.state=='approved'),'approved_at','Measurements')
        states = {}
        if commercial:
            orders = related('variation')
            states = Counter(v.state.replace('_',' ').title() for v in orders)
            pending = orders.filtered(lambda v:v.state in PENDING)
            client = pending.filtered(lambda v:v.state=='awaiting_client')
            card('Internal variation review',pending.filtered(lambda v:v.state=='submitted'),'submitted_at','net_variation_amount')
            card('Client review',client,'sent_at','net_variation_amount')
            card('Approved internally · send for review',pending.filtered(lambda v:v.state=='internal_approved'),
                 'internal_approved_at','net_variation_amount')
            card('Stale proposals',pending.filtered('stale'),'submitted_at')
            for c in client.contract_id:
                flags[c.id].append('Client review')
            if group('manager'):
                card('Missing client authorization',pending.filtered(lambda v:not any(
                    g._eligible() for g in v.contract_id.client_ids)))
            period(orders.filtered(lambda v:v.state=='approved'),'client_approved_at','Variations','net_variation_amount')
        if commercial or finance:
            certs = related('certificate')
            card('Approve certificates',certs.filtered(lambda x:x.state=='submitted'),'submitted_at','amount')
            card('Certification capacity conflicts',certs.filtered(lambda x:x.state=='submitted' and
                any(l.quantity>l.allocation_event_id.certifiable for l in x.line_ids)),'submitted_at')
            card('Recertification holds · lines',contracts.segment_ids.filtered('on_hold'))
            period(certs.filtered(lambda x:x.state=='approved'),'approved_at','Certificates','amount')
        if finance:
            linked = self.env['account.move'].sudo().search([
                ('boq_contract_id','in',contracts.ids)]).grouped(lambda move:move.boq_contract_id.id)
            allocations = related('billing.allocation')
            drafts = allocations.filtered(lambda a:a.state=='draft' and not a.source_id)
            if group('billing') and self.env['account.move'].has_access('read'):
                card('Post draft invoices',drafts.move_id._filtered_access('read'))
            else:
                card('Draft invoices · one allocation per document',drafts.browse(
                    [part[0].id for part in drafts.grouped('move_id').values()]))
            card('Credit decisions · allocations',allocations.filtered(lambda a:a.disposition in ('pending','review','dispute')),
                 amount='amount')
            for move,parts in allocations.filtered(lambda a:a.state=='posted').grouped('move_id').items():
                day = move.sudo().date
                if start<=day<=end:
                    months[day.strftime('%Y-%m')]['Credits' if parts.source_id else 'Invoices'] += sum(parts.mapped('amount')) if single else 1
        for index,c in enumerate(contracts):
            item = dict(id=c.id,ref=c.reference,project=c.project_id.name,customer=c.partner_id.name,
                        manager=c.manager_id.name,currency=c.currency_id.name,metrics=[])
            if finance:
                values,bad = c._balances_now(linked)
                if bad:
                    problems |= c
                    flags[c.id].append('Reconciliation required')
                elif c.available_amount > 0:
                    flags[c.id].append('Ready to bill')
                if money:
                    totals.update(values)
                if page*PAGE<=index<(page+1)*PAGE:
                    item.update(metrics=c._indicators(values)[:15],pending=c.internal_count+c.awaiting_count if commercial else None)
            if flags[c.id] and len(attention)<PAGE:
                attention.append(dict(id=c.id,ref=c.reference,reason=' · '.join(flags[c.id])))
            if page*PAGE<=index<(page+1)*PAGE:
                rows.append(dict(item,reason=' · '.join(flags[c.id])))
        if finance:
            card('Billing integrity · contracts',problems)
            card('Open billing discrepancies',contracts.exception_ids.filtered(
                lambda x:not x.resolved and x.name!='Posted credit awaiting disposition'))
            if group('admin'):
                rules = self.env['gt.boq.reminder'].search([('company_id','in',contracts.company_id.ids),
                    ('enabled','=',True),('result','!=',False)])
                card('Reminder processing errors',rules.filtered(lambda r:not r.result.endswith('· 0 errors')),'write_date')
            card('Available for billing · certificates',certs.filtered(lambda x:x.state=='approved' and x.contract_id not in problems and
                 any(l.available_qty>0 for l in x.line_ids)),'approved_at')
            if problems:
                totals.pop('available_amount',None)
        overdue = self.env['mail.activity']
        for records in [contracts]+([sheets] if site else [])+([orders] if commercial else [])+([certs] if commercial or finance else []):
            overdue |= self.env['mail.activity'].search([('res_model','=',records._name),('res_id','in',records.ids),
                ('user_id','=',self.env.uid),('automated','=',True),('summary','=like','BOQ %'),('date_deadline','<',fields.Date.context_today(self))])
        card('My overdue reviews',overdue,False)
        if drill:
            if drill not in actions:
                raise AccessError('Unavailable category.')
            recs = actions[drill]
            recs.check_access('read')
            return dict(type='ir.actions.act_window',name=drill,res_model=recs._name,
                        views=[(False,'list'),(False,'form')],domain=[('id','in',recs.ids)])
        charts = []
        def chart(title, data, monetary=False):
            scale = max([abs(x) for x in data.values()] or [0]) or 1
            if data:
                charts.append(dict(title=title, bars=[dict(label=k,value=format_amount(self.env,v,cur)
                    if monetary else str(v),width=100*abs(v)/scale) for k,v in data.items()]))
        if money and not problems:
            chart('Contract value',{LABELS[k]:totals[k] for k in ('original_amount','approved_net','revised_amount')},True)
            chart('Certified work',{LABELS[k]:totals[k] for k in ('net_amount','reserved_amount','held_amount','available_amount')},True)
        chart('Variation status',states)
        for month,data in sorted(months.items(),reverse=True):
            chart(month+' · '+(cur.name if single else 'counts'),{k:v for k,v in data.items() if k!='Measurements'},single)
        return dict(options=options, cards=cards, rows=rows, count=len(contracts), more=len(contracts)>(page+1)*PAGE,
            currency=cur.name if single else '', warning=len(problems), charts=charts, attention=attention, issues=issues,
            measurements=sum(x['Measurements'] for x in months.values()) if site else None,
            metrics=contracts[:1]._indicators(totals) if money else [])
