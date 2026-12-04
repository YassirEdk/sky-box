# -*- coding: utf-8 -*-
from odoo import api, fields, models


class SkyboxPickerLog(models.Model):
    """Historique des connexions des pickers et des ordres redistribues."""
    _name = 'skybox.picker.log'
    _description = "Picker history"
    _order = 'date desc, id desc'

    user_id = fields.Many2one(
        comodel_name='res.users', string="Picker",
        required=True, ondelete='cascade', index=True)
    date = fields.Datetime(string="Date", required=True, default=fields.Datetime.now)
    event = fields.Selection(
        selection=[
            ('login', "Login"),
            ('logout', "Logout"),
            ('inactive', "Inactive / out of cycle"),
            ('reassigned', "Reassigned orders"),
            ('balanced', "Rebalancing"),
        ],
        string="Event", required=True)
    order_ids = fields.Many2many(
        comodel_name='skybox.preparation.order', string="Active orders")
    order_count = fields.Integer(string="Active orders count")
    warning = fields.Boolean(
        string="Alert", help="Left the cycle with active orders assigned.")
    note = fields.Text(string="Detail")

    @api.model
    def _log(self, user, event, orders=None, note=False):
        orders = orders or self.env['skybox.preparation.order']
        return self.create({
            'user_id': user.id,
            'event': event,
            'order_ids': [(6, 0, orders.ids)],
            'order_count': len(orders),
            'warning': event not in ('login', 'balanced') and bool(orders),
            'note': note,
        })
