# -*- coding: utf-8 -*-
from odoo import fields, models


class HrEmployee(models.Model):
    _inherit = 'hr.employee'

    warehouse_id = fields.Many2one(
        comodel_name='stock.warehouse',
        string="Warehouse",
        help="Warehouse this employee is assigned to.",
    )
