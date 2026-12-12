# Copyright 2026 Golok Technology. License OPL-1.
from odoo import api, fields, models
from .boq import Contract, reject


class ItemMeasurementSummary(models.Model):
    _inherit = 'gt.boq.item'

    _measurement_derived = {'project_id', 'partner_id', 'manager_id', 'authorized_quantity', 'measured_quantity',
        'pending_quantity', 'remaining_quantity', 'excess_quantity', 'projected_excess_quantity',
        'physical_progress', 'progress_applicable', 'latest_measurement_date', 'quantity_status'}

    @api.model_create_multi
    def create(self, vals_list):
        reject(self.env.context, {'default_' + f for f in self._measurement_derived})
        for vals in vals_list:
            reject(vals, self._measurement_derived)
        return super().create(vals_list)

    def write(self, vals):
        reject(vals, self._measurement_derived)
        return super().write(vals)

    project_id = fields.Many2one(related='contract_id.project_id', store=True)
    partner_id = fields.Many2one(related='contract_id.partner_id', store=True)
    manager_id = fields.Many2one(related='contract_id.manager_id', store=True)
    authorized_quantity = fields.Float(compute='_compute_measurement_summary', digits='Product Unit')
    measured_quantity = fields.Float(compute='_compute_measurement_summary', digits='Product Unit')
    pending_quantity = fields.Float(compute='_compute_measurement_summary', digits='Product Unit')
    remaining_quantity = fields.Float(compute='_compute_measurement_summary', digits='Product Unit')
    excess_quantity = fields.Float(compute='_compute_measurement_summary', search='_search_excess_quantity', digits='Product Unit')
    projected_excess_quantity = fields.Float(compute='_compute_measurement_summary', search='_search_projected_excess', digits='Product Unit')
    physical_progress = fields.Float(compute='_compute_measurement_summary', string='Physical Progress (%)')
    progress_applicable = fields.Boolean(compute='_compute_measurement_summary')
    latest_measurement_date = fields.Date(compute='_compute_measurement_summary', search='_search_latest_measurement_date')
    quantity_status = fields.Selection([('within', 'Within Limit'), ('full', 'Fully Measured'),
                                        ('excess', 'Excess Measurement')], compute='_compute_measurement_summary')

    @api.depends_context('uid')
    def _compute_measurement_summary(self):
        service = self.env['gt.boq.quantity.service']
        approved = self.filtered(lambda i: i.contract_id.state == 'active')
        baseline = service._authorization(approved)
        totals = service._totals(self)
        pending = service._totals(self, pending=True)
        dates = {}
        # Grouping across a related path is not an aggregate API. Use a stored
        # related work date on lines so this remains one access-filtered query.
        for item, date in self.env['gt.boq.measurement.line']._read_group(
                [('boq_item_id', 'in', self.ids), ('measurement_state', '=', 'approved')],
                ['boq_item_id'], ['measurement_date:max']):
            dates[item.id] = date
        for item in self:
            a = baseline.get(item.id, {}).get('authorized_quantity', item.quantity)
            p = item.uom_id.round(totals.get(item.id, 0))
            item.authorized_quantity = a
            item.measured_quantity = p
            item.pending_quantity = item.uom_id.round(pending.get(item.id, 0))
            item.remaining_quantity = item.uom_id.round(max(a - p, 0))
            item.excess_quantity = item.uom_id.round(max(p - a, 0))
            item.projected_excess_quantity = item.uom_id.round(max(p + item.pending_quantity - a, 0))
            item.progress_applicable = bool(a)
            item.physical_progress = p / a * 100 if a else 0
            item.latest_measurement_date = dates.get(item.id)
            item.quantity_status = 'excess' if item.uom_id.compare(p, a) > 0 else 'full' if item.uom_id.compare(p, a) == 0 else 'within'

    def _search_quantity(self, field, operator, value):
        # No privileged SQL: candidates and aggregates obey the user's rules.
        # Phase 2 exposes positive excess filters; arbitrary numeric searches are
        # deliberately rejected rather than returning misleading results.
        if operator != '>' or value != 0:
            from odoo.exceptions import UserError
            raise UserError('Use the positive excess filters.')
        candidates = self.search([('contract_id.state', '=', 'active')])
        return [('id', 'in', candidates.filtered(lambda i: i[field] > 0).ids)]

    def _search_excess_quantity(self, operator, value):
        return self._search_quantity('excess_quantity', operator, value)

    def _search_projected_excess(self, operator, value):
        return self._search_quantity('projected_excess_quantity', operator, value)

    def _search_latest_measurement_date(self, operator, value):
        from odoo.exceptions import UserError
        if operator not in ('=', '!=', '>', '>=', '<', '<=', 'in', 'not in'):
            raise UserError('Use a date or date range to filter latest measurements.')
        values = value if operator in ('in', 'not in') else [value]
        dates = [fields.Date.to_date(v) if v else False for v in values]
        items = self.search([])
        latest = {item.id: date for item, date in self.env['gt.boq.measurement.line']._read_group(
            [('boq_item_id', 'in', items.ids), ('measurement_state', '=', 'approved')],
            ['boq_item_id'], ['measurement_date:max'])}
        def matches(item):
            actual = latest.get(item.id, False)
            if operator in ('=', 'in'):
                return actual in dates
            if operator in ('!=', 'not in'):
                return actual not in dates
            if not actual or not dates[0]:
                return False
            return {'>': actual > dates[0], '>=': actual >= dates[0],
                    '<': actual < dates[0], '<=': actual <= dates[0]}[operator]
        return [('id', 'in', items.filtered(matches).ids)]

    def action_measurements(self):
        self.ensure_one()
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'name': 'Approved Item Measurements',
            'res_model': 'gt.boq.measurement', 'view_mode': 'list,form',
            'domain': [('line_ids.boq_item_id', '=', self.id), ('state', '=', 'approved')]}


class ContractMeasurementSummary(models.Model):
    _inherit = 'gt.boq.contract'

    _technical = Contract._technical | {'measurement_count', 'pending_measurement_count', 'correction_count', 'excess_item_count'}

    measurement_count = fields.Integer(compute='_compute_measurement_counts')
    pending_measurement_count = fields.Integer(compute='_compute_measurement_counts')
    correction_count = fields.Integer(compute='_compute_measurement_counts')
    excess_item_count = fields.Integer(compute='_compute_measurement_counts')

    @api.depends_context('uid')
    def _compute_measurement_counts(self):
        counts = {c.id: [0, 0, 0] for c in self}
        for c, state, kind, count in self.env['gt.boq.measurement']._read_group(
                [('contract_id', 'in', self.ids)], ['contract_id', 'state', 'measurement_type'], ['__count']):
            counts[c.id][0] += count
            counts[c.id][1] += count if state in ('submitted', 'verified') else 0
            counts[c.id][2] += count if kind == 'correction' else 0
        items = self.env['gt.boq.item'].search([('contract_id', 'in', self.ids)])
        items.mapped('excess_quantity')
        for c in self:
            c.measurement_count, c.pending_measurement_count, c.correction_count = counts[c.id]
            c.excess_item_count = len(items.filtered(lambda i: i.contract_id == c and i.excess_quantity > 0))

    def action_measurements(self):
        self.ensure_one()
        self.check_access('read')
        return {'type': 'ir.actions.act_window', 'name': 'Measurements', 'res_model': 'gt.boq.measurement',
            'view_mode': 'list,form', 'domain': [('contract_id', '=', self.id)],
            'context': {'default_contract_id': self.id}}

    def action_pending_measurements(self):
        action = self.action_measurements()
        action['domain'].append(('state', 'in', ['submitted', 'verified']))
        return action

    def action_corrections(self):
        action = self.action_measurements()
        action['domain'].append(('measurement_type', '=', 'correction'))
        return action

    def action_excess_items(self):
        self.ensure_one()
        self.check_access('read')
        action = self.env['ir.actions.act_window']._for_xml_id('gt_construction_boq_changes.action_excess_items')
        action['domain'] = [('contract_id', '=', self.id), ('excess_quantity', '>', 0)]
        return action
