# -*- coding: utf-8 -*-
from odoo import fields, models


class SkyboxCourier(models.Model):
    _name = 'skybox.courier'
    _description = "Carrier"
    _order = 'name'

    name = fields.Char(string="Name", required=True)
    code = fields.Char(string="Code")
    active = fields.Boolean(string="Active", default=True)
