# Copyright 2026 Golok Technology. License OPL-1.
import json

from odoo import http
from odoo.addons.portal.controllers.portal import CustomerPortal
from odoo.exceptions import UserError
from odoo.http import request
from odoo.http.stream import content_disposition
from odoo.tools import format_amount

BASE = '/my/construction-variations'
MODULE = 'gt_construction_boq_changes.'


class ConstructionPortal(CustomerPortal):
    def _allowed(self, target=None):
        return request.env['gt.boq.variation']._portal_records(target)

    def _public(self, v):
        # Never put elevated records, the internal digest payload, private
        # documents, activities or internal review fields in QWeb's context.
        def money(number):
            return format_amount(v.env, number, v.currency_id)

        data = json.loads(v.proposal_snapshot)
        result = dict(url=f'{BASE}/{v.id}', reference=v.reference, contract=v.contract_id.reference,
            project=v.project_id.name, title=data['title'], description=data['description'],
            submitted=v.submitted_at, currency=v.currency_id.name, version=v.proposal_version,
            status='Review required' if v.stale else v.state.replace('_', ' ').title(),
            pending=v.state == 'awaiting_client' and not v.stale, fingerprint=v.proposal_digest,
            decided=v.client_approved_at, comment=v.client_approval_comment or v.rejection_reason,
            files=[(f['id'], f['name']) for f in data['files'] if f['shared']], lines=[])
        for k in ('original', 'current', 'additions', 'deductions', 'net', 'proposed'):
            result[k] = money(data[k])
        for line in data['lines']:
            identity = line['identity']
            rates = {tid: rate for tid, _, rate, _ in line['components']}
            result['lines'].append(dict(code=identity['code'], name=identity['name'],
                description=identity['description'], unit=identity['uom']['name'],
                section=identity['section_code'], product=identity['product']['name'],
                cuts=[(tid, qty, rates[tid]) for tid, qty in line['cuts']],
                kind={'rate': 'Prospective rate change', 'new': 'New item', 'omit': 'Omission',
                      'increase': 'Increase', 'decrease': 'Decrease'}[line['kind']],
                current=line['current_authorized_quantity'], revised=line['revised_quantity'],
                before=line['schedule'], after=line['proposed_schedule'], impact=money(line['financial_impact']),
                excess=line['excess_authorized'], rate=line['rate']))
        return result

    @http.route(BASE, type='http', auth='user', website=True, methods=['GET'])
    def variations(self, **kw):
        return request.render(MODULE + 'portal_list', {'rows': [self._public(v) for v in self._allowed()]},
                              headers={'Cache-Control': 'private, no-store'})

    @http.route(BASE + '/<int:vid>', type='http', auth='user', website=True, methods=['GET'])
    def variation(self, vid, **kw):
        v = self._allowed(vid)
        if not v:
            raise request.not_found()
        labels = {'awaiting_client': 'Requested client review', 'approved': 'Client approved',
                  'rejected': 'Client rejected', 'returned': 'Withdrawn for revision'}
        history = [(log.proposal_version, log.occurred_at, labels[log.operation])
                   for log in v.log_ids.sorted('id') if log.operation in labels and
                   (log.new_state == 'awaiting_client' or log.previous_state == 'awaiting_client')]
        return request.render(MODULE + 'portal_detail', {'v': self._public(v), 'history': history},
                              headers={'Cache-Control': 'private, no-store'})

    @http.route(BASE + '/<int:vid>/decision', type='http', auth='user', website=True, methods=['POST'], csrf=True)
    def decide(self, vid, **params):
        v = self._allowed(vid)
        if not v:
            raise request.not_found()
        allowed = {'version', 'fingerprint', 'decision', 'confirm', 'comment', 'reference'}
        if (set(params) - allowed or set(request.httprequest.form) - allowed - {'csrf_token'} or
                not {'version', 'fingerprint', 'decision'} <= params.keys() or
                any(not isinstance(x, str) or len(x) > 4000 or '\x00' in x for x in params.values()) or
                request.httprequest.files or
                request.httprequest.args or any(len(xs) != 1 for _, xs in request.httprequest.form.lists())):
            return request.make_response('Invalid decision fields.', status=400)
        try:
            v._client_decide(**params)
        except UserError:
            return request.make_response('Decision not recorded. Check confirmation or rejection reason and reload '
                                         'the current proposal. Contact the contract manager if it has changed.', status=409)
        return request.redirect(f'{BASE}/{vid}', code=303)

    @http.route(BASE + '/<int:vid>/evidence/<int:version>/<int:file_id>', type='http', auth='user',
                website=True, methods=['GET'])
    def evidence(self, vid, version, file_id, **kw):
        v = self._allowed(vid)
        if not v or v.proposal_version != version:
            raise request.not_found()
        reviewed = {f['id']: f['checksum'] for f in json.loads(v.proposal_snapshot)['files'] if f['shared']}
        a = v.shared_ids.filtered(lambda f: f.id == file_id)
        if not a or reviewed.get(file_id) != a.checksum or a.res_model != v._name or a.res_id != v.id:
            raise request.not_found()
        return request.make_response(a.raw.content, headers=[('Content-Type', 'application/octet-stream'),
            ('Content-Disposition', content_disposition(a.name)), ('X-Content-Type-Options', 'nosniff'),
            ('Cache-Control', 'private, no-store'), ('Content-Security-Policy', "default-src 'none'")])

    @http.route(BASE + '/<int:vid>/print/<int:version>', type='http', auth='user', methods=['GET'])
    def print_variation(self, vid, version, **kw):
        from ..models.reports import PORTAL_PRINT
        v = self._allowed(vid)
        if not v or v.proposal_version != version or v.stale or v.state not in ('approved','awaiting_client'):
            raise request.not_found()
        try:
            report = request.env['ir.actions.report'].with_context(boq_print=PORTAL_PRINT, boq_version=version, force_report_rendering=True)
            content, _ = report._render_qweb_pdf(MODULE+'pdf_customer', [vid])
        except UserError:
            raise request.not_found()
        return request.make_response(content, headers=[('Content-Type','application/pdf'),
            ('Content-Disposition',content_disposition(f'variation-{vid}-v{version}.pdf')),
            ('Cache-Control','private, no-store')])
