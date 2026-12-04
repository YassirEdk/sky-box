# -*- coding: utf-8 -*-
from odoo import fields, models


class SkyboxCheckTnWizard(models.TransientModel):
    _name = 'skybox.check.tn.wizard'
    _description = "Check TN result"

    summary = fields.Char(string="Summary", readonly=True)
    line_ids = fields.One2many(
        comodel_name='skybox.check.tn.line',
        inverse_name='wizard_id', string="Results",
    )


class SkyboxCheckTnLine(models.TransientModel):
    _name = 'skybox.check.tn.line'
    _description = "Check TN result line"

    wizard_id = fields.Many2one(
        comodel_name='skybox.check.tn.wizard', ondelete='cascade',
    )
    tracking_number = fields.Char(string="Tracking number", readonly=True)
    status = fields.Char(string="Status", readonly=True)
    message = fields.Char(string="Message", readonly=True)
    skybill = fields.Char(string="Skybill", readonly=True)
    courier = fields.Char(string="Carrier", readonly=True)
    declared_value = fields.Float(string="Declared value", readonly=True)
    currency = fields.Char(string="Currency", readonly=True)
    prealerte_id = fields.Many2one(
        comodel_name='skybox.prealerte', string="Pre-alert", readonly=True,
    )
