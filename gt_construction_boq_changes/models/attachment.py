# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, models
from odoo.exceptions import AccessError


class Attachment(models.Model):
    _inherit = 'ir.attachment'

    def _boq_target(self, values):
        model = values.get('res_model')
        res_id = values.get('res_id')
        if model in ('gt.boq.contract', 'gt.boq.section', 'gt.boq.item', 'gt.boq.evidence') and res_id:
            record = self.env[model].browse(res_id)
            record.check_access('read')
            contract = record if model == 'gt.boq.contract' else record.contract_id
            return contract
        return self.env['gt.boq.contract']

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            contract = self._boq_target(vals)
            if contract:
                if vals.get('public') or vals.get('access_token'):
                    raise AccessError('BOQ evidence cannot be public or token accessible.')
                if vals.get('res_model') == 'gt.boq.evidence':
                    raise AccessError('Approval evidence is system generated.')
                contract._draft()
        return super().create(vals_list)

    def write(self, vals):
        for attachment in self:
            old = {'res_model': attachment.res_model, 'res_id': attachment.res_id}
            contract = self._boq_target(old)
            target = self._boq_target({**old, **vals})
            if contract or target:
                if vals.get('public') or vals.get('access_token'):
                    raise AccessError('BOQ evidence cannot be public or token accessible.')
                if contract:
                    contract._draft()
                if target and target != contract:
                    target._draft()
                if attachment.res_model == 'gt.boq.evidence':
                    raise AccessError('Approval evidence is immutable.')
        return super().write(vals)

    def unlink(self):
        for attachment in self:
            contract = self._boq_target({'res_model': attachment.res_model, 'res_id': attachment.res_id})
            if contract:
                contract._draft()
                if attachment.res_model == 'gt.boq.evidence':
                    raise AccessError('Approval evidence is immutable.')
        return super().unlink()
