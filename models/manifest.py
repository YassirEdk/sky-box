# -*- coding: utf-8 -*-
from odoo import fields, models


class SkyboxManifest(models.Model):
    _name = 'skybox.manifest'
    _description = "Manifest"
    _order = 'date desc, id desc'

    name = fields.Char(string="Reference", required=True)
    date = fields.Date(string="Date", default=fields.Date.context_today)
    courier_id = fields.Many2one('skybox.courier', string="Transporteur")
    note = fields.Text(string="Notes")
