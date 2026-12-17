# -*- coding: utf-8 -*-
from odoo import fields, models


class StockWarehouse(models.Model):
    _inherit = 'stock.warehouse'

    skybox_code = fields.Char(
        string="Shiplik code", index=True,
        help="warehouseCode sent by Shiplik (e.g. WH-2026-00003).",
    )
