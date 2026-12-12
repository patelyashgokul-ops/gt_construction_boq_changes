from odoo import api, SUPERUSER_ID


def migrate(cr, version):
    api.Environment(cr, SUPERUSER_ID, {})['gt.boq.contract']._migrate_commercial()
