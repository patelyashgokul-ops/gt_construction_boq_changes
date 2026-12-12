# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, models
from odoo.exceptions import AccessError


class Attachment(models.Model):
    _inherit = 'ir.attachment'

    def _boq_target(self, values):
        model = values.get('res_model')
        res_id = values.get('res_id')
        if model == 'mail.message' and res_id:
            message = self.env['mail.message'].browse(res_id).exists()
            if not message:
                return self.env['gt.boq.contract']
            message.check_access('read')
            if message.model != 'mail.message':
                return self._boq_target({'res_model': message.model, 'res_id': message.res_id})
        if model in ('gt.boq.variation', 'gt.boq.variation.line') and res_id:
            record = self.env[model].browse(res_id)
            record.check_access('read')
            return record if model == 'gt.boq.variation' else record.variation_id
        if model in ('gt.boq.measurement', 'gt.boq.measurement.line') and res_id:
            record = self.env[model].browse(res_id)
            record.check_access('read')
            return record if model == 'gt.boq.measurement' else record.measurement_id
        if model == 'gt.boq.correction.wizard' and res_id:
            record = self.env[model].browse(res_id)
            record.check_access('read')
            record.measurement_id.check_access('read')
            return record
        if model in ('gt.boq.contract', 'gt.boq.section', 'gt.boq.item', 'gt.boq.evidence') and res_id:
            record = self.env[model].browse(res_id)
            record.check_access('read')
            contract = record if model == 'gt.boq.contract' else record.contract_id
            return contract
        return self.env['gt.boq.contract']

    @api.model_create_multi
    def create(self, vals_list):
        # Include context defaults before authorization; they are caller supplied too.
        defaults = self.default_get(['res_model', 'res_id', 'public', 'access_token'])
        vals_list = [{**defaults, **vals} for vals in vals_list]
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
                if contract and contract._name in ('gt.boq.measurement', 'gt.boq.variation') and any(
                        key in vals and vals[key] != old[key] for key in ('res_model', 'res_id')):
                    raise AccessError('Measurement evidence cannot be reparented.')
                if vals.get('public', attachment.public) or vals.get('access_token', attachment.access_token):
                    raise AccessError('BOQ evidence cannot be public or token accessible.')
                if contract:
                    if contract._name == 'gt.boq.variation' and contract._reviewed_file(attachment.id):
                        raise AccessError('Reviewed evidence is permanent.')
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
                if contract._name == 'gt.boq.variation' and contract._reviewed_file(attachment.id):
                    raise AccessError('Reviewed evidence is permanent.')
                contract._draft()
                if attachment.res_model == 'gt.boq.evidence':
                    raise AccessError('Approval evidence is immutable.')
        return super().unlink()


    def _has_attachments_ownership(self, attachment_tokens):
        allowed = super()._has_attachments_ownership(attachment_tokens)
        if not allowed:
            return False
        # The standard method has already authorized the supplied ownership
        # credential. Inspect only resource metadata with elevation, then require
        # real user access for BOQ resources instead of accepting that credential.
        for attachment in self:
            metadata = attachment.sudo()
            contract = metadata._boq_target({'res_model': metadata.res_model, 'res_id': metadata.res_id})
            if contract and not attachment.sudo(False).has_access('write'):
                return False
        return True


class BoqBinary(models.AbstractModel):
    _inherit = 'ir.binary'

    def _find_record(self, xmlid=None, res_model='ir.attachment', res_id=None, access_token=None, field=None):
        record = super()._find_record(xmlid=xmlid, res_model=res_model, res_id=res_id,
                                      access_token=access_token, field=field)
        # Odoo's standard binary helper may return a sudo record after validating
        # a scoped token. For BOQ evidence, also enforce the actual caller's parent
        # access. Reuse that already-authorized record solely to identify its parent.
        if record._name == 'ir.attachment':
            contract = self.env['ir.attachment']._boq_target({
                'res_model': record.res_model, 'res_id': record.res_id})
            if contract:
                record = record.with_env(self.env)
                record.check_access('read')
        return record


class BoqMessage(models.Model):
    _inherit = 'mail.message'

    @api.model_create_multi
    def create(self, vals_list):
        defaults = self.default_get(['model', 'res_id', 'attachment_ids'])
        vals_list = [{**defaults, **vals} for vals in vals_list]
        for vals in vals_list:
            if vals.get('attachment_ids'):
                contract = self.env['ir.attachment']._boq_target({
                    'res_model': vals.get('model'), 'res_id': vals.get('res_id')})
                if contract:
                    contract._draft()
        return super().create(vals_list)

    def write(self, vals):
        for message in self:
            attachment = self.env['ir.attachment']
            contract = attachment._boq_target({'res_model': message.model, 'res_id': message.res_id})
            changed_parent = (vals.get('model', message.model), vals.get('res_id', message.res_id)) != (message.model, message.res_id)
            if contract and changed_parent:
                raise AccessError('BOQ chatter cannot be reparented.')
            if contract and vals.get('attachment_ids'):
                contract._draft()
            if changed_parent:
                target = attachment._boq_target({'res_model': vals.get('model', message.model),
                                                  'res_id': vals.get('res_id', message.res_id)})
                if target:
                    target._draft()
        return super().write(vals)

    def unlink(self):
        for message in self:
            if message.attachment_ids:
                contract = self.env['ir.attachment']._boq_target({'res_model': message.model, 'res_id': message.res_id})
                if contract:
                    contract._draft()
        return super().unlink()
