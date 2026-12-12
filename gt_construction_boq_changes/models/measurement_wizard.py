# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, fields, models, Command
from odoo.exceptions import ValidationError
from .boq import role


class AddItems(models.TransientModel):
    _name = 'gt.boq.add.items'
    _description = 'Add BOQ Items'

    measurement_id = fields.Many2one('gt.boq.measurement', required=True)
    contract_id = fields.Many2one(related='measurement_id.contract_id')
    section_id = fields.Many2one('gt.boq.section', domain="[('contract_id', '=', contract_id)]")
    item_ids = fields.Many2many('gt.boq.item', domain="[('contract_id', '=', contract_id), ('section_id', '=?', section_id)]")
    line_ids = fields.One2many('gt.boq.add.items.line', 'wizard_id')

    def action_load(self):
        self.ensure_one()
        self.check_access('write')
        self.measurement_id._draft()
        if self.measurement_id.measurement_type != 'standard':
            raise ValidationError('Add Items is available only for standard measurements.')
        self.item_ids.check_access('read')
        if any(i.contract_id != self.contract_id for i in self.item_ids):
            raise ValidationError('Select BOQ items from the measurement contract.')
        if self.section_id and self.section_id.contract_id != self.contract_id:
            raise ValidationError('Section must belong to the measurement contract.')
        existing = self.measurement_id.line_ids.boq_item_id | self.line_ids.boq_item_id
        self.write({'line_ids': [Command.create({'boq_item_id': i.id}) for i in self.item_ids - existing]})
        return {'type': 'ir.actions.act_window', 'res_model': self._name, 'res_id': self.id,
                'view_mode': 'form', 'target': 'new'}

    def action_add(self):
        self.ensure_one()
        self.check_access('read')
        self.measurement_id._draft()
        if not self.line_ids or self.measurement_id.measurement_type != 'standard':
            raise ValidationError('Select items and enter their actual quantities first.')
        self.env['gt.boq.measurement.line'].create([{'measurement_id': self.measurement_id.id,
            'boq_item_id': l.boq_item_id.id, 'current_quantity': l.current_quantity,
            'work_location': l.work_location} for l in self.line_ids])
        return {'type': 'ir.actions.act_window_close'}


class AddItemsLine(models.TransientModel):
    _name = 'gt.boq.add.items.line'
    _description = 'Selected BOQ Measurement Entry'

    wizard_id = fields.Many2one('gt.boq.add.items', required=True, ondelete='cascade')
    boq_item_id = fields.Many2one('gt.boq.item', required=True)
    code = fields.Char(related='boq_item_id.code')
    description = fields.Char(related='boq_item_id.name')
    section_id = fields.Many2one(related='boq_item_id.section_id')
    uom_id = fields.Many2one(related='boq_item_id.uom_id')
    original_quantity = fields.Float(related='boq_item_id.quantity', digits='Product Unit')
    authorized_quantity = fields.Float(related='boq_item_id.authorized_quantity', digits='Product Unit')
    previous_quantity = fields.Float(related='boq_item_id.measured_quantity', digits='Product Unit')
    remaining_quantity = fields.Float(related='boq_item_id.remaining_quantity', digits='Product Unit')
    current_quantity = fields.Float(digits='Product Unit', help='Enter actual incremental work; never prefilled with remaining scope.')
    work_location = fields.Char()


class CorrectionWizard(models.TransientModel):
    _name = 'gt.boq.correction.wizard'
    _description = 'Create Quantity Correction'

    measurement_id = fields.Many2one('gt.boq.measurement', required=True)
    contract_id = fields.Many2one(related='measurement_id.contract_id')
    source_line_id = fields.Many2one('gt.boq.measurement.line', required=True,
        domain="[('measurement_id', '=', measurement_id), ('measurement_state', '=', 'approved'), ('measurement_type', '=', 'standard')]")
    boq_item_id = fields.Many2one(related='source_line_id.boq_item_id')
    uom_id = fields.Many2one(related='source_line_id.uom_id')
    original_quantity = fields.Float(related='source_line_id.approved_quantity_snapshot', digits='Product Unit')
    corrected_quantity = fields.Float(compute='_compute_remaining', digits='Product Unit')
    remaining_quantity = fields.Float(compute='_compute_remaining', digits='Product Unit')
    correction_quantity = fields.Float(required=True, digits='Product Unit')
    # The native binary widget needs a persisted transient ID before upload.
    # Require the reason in the form and action, allowing an incomplete dialog.
    reason = fields.Text()
    evidence_reference = fields.Char()
    attachment_ids = fields.Many2many('ir.attachment', string='Supporting Evidence')
    measurement_date = fields.Date(required=True, default=fields.Date.context_today)

    def _draft(self):
        """Authorize private temporary evidence without unlocking its source."""
        role(self.env, 'engineer', 'surveyor')
        self.check_access('write')
        self.measurement_id.check_access('read')
        self.contract_id._lock()
        self.contract_id.project_id.check_access('read')
        if any(w.measurement_id.state != 'approved' or w.measurement_id.measurement_type != 'standard' for w in self):
            raise ValidationError('Correction evidence requires an approved standard measurement source.')

    @api.depends('source_line_id')
    def _compute_remaining(self):
        groups = self.env['gt.boq.measurement.line']._read_group([
            ('correction_source_line_id', 'in', self.source_line_id.ids), ('measurement_state', '=', 'approved')],
            ['correction_source_line_id'], ['current_quantity:sum'])
        totals = {s.id: q for s, q in groups}
        for w in self:
            w.corrected_quantity = totals.get(w.source_line_id.id, 0)
            w.remaining_quantity = w.original_quantity - w.corrected_quantity

    def action_create(self):
        self.ensure_one()
        self.check_access('read')
        role(self.env, 'engineer', 'surveyor')
        self.measurement_id.check_access('read')
        self.source_line_id.check_access('read')
        if self.source_line_id.measurement_id != self.measurement_id:
            raise ValidationError('Select a source line belonging to the original measurement.')
        if not (self.reason or '').strip() or not ((self.evidence_reference or '').strip() or self.attachment_ids):
            raise ValidationError('A correction reason and supporting evidence or an external reference are required.')
        self.attachment_ids.check_access('write')
        if any(a.res_model != self._name or a.res_id != self.id for a in self.attachment_ids):
            raise ValidationError('Upload correction evidence to this wizard; existing evidence cannot be moved.')
        m = self.env['gt.boq.measurement'].create({'contract_id': self.contract_id.id,
            'measurement_type': 'correction', 'name': 'Correction of %s' % self.measurement_id.reference,
            'measurement_date': self.measurement_date, 'period_start': self.measurement_date,
            'period_end': self.measurement_date, 'location_description': self.measurement_id.location_description,
            'correction_reason': self.reason, 'evidence_reference': self.evidence_reference,
            'line_ids': [Command.create({'boq_item_id': self.boq_item_id.id,
                'current_quantity': self.correction_quantity, 'correction_source_line_id': self.source_line_id.id})]})
        self.attachment_ids.write({'res_model': m._name, 'res_id': m.id})
        return {'type': 'ir.actions.act_window', 'res_model': m._name, 'res_id': m.id, 'view_mode': 'form'}
