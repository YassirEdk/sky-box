# -*- coding: utf-8 -*-
from datetime import datetime, timedelta

from odoo import api, fields, models

from .stock_location import STOCK_ALERT_DAYS_DEFAULT, STOCK_ALERT_DAYS_PARAM


class SkyboxStockAlertDismiss(models.Model):
    """Rappel "colis anciens" : colis pour lesquels un utilisateur a choisi
    "Ne plus me rappeler". Ils n'apparaissent plus dans SA notification
    (les autres utilisateurs la recoivent toujours)."""
    _name = 'skybox.stock.alert.dismiss'
    _description = "Rappel colis anciens ignore"

    user_id = fields.Many2one(
        'res.users', string="Utilisateur", required=True, ondelete='cascade',
        default=lambda self: self.env.user, index=True)
    picking_id = fields.Many2one(
        'stock.picking', string="Colis (reception)", required=True,
        ondelete='cascade')

    _sql_constraints = [
        ('user_picking_uniq', 'unique(user_id, picking_id)',
         "Ce colis est deja ignore pour cet utilisateur."),
    ]

    @api.model
    def _alert_days(self):
        value = self.env['ir.config_parameter'].sudo().get_param(
            STOCK_ALERT_DAYS_PARAM, STOCK_ALERT_DAYS_DEFAULT)
        try:
            return int(value) or STOCK_ALERT_DAYS_DEFAULT
        except (TypeError, ValueError):
            return STOCK_ALERT_DAYS_DEFAULT

    @api.model
    def skybox_get_alerts(self):
        """Colis en stock (emplacements du menu Stock) depuis au moins N jours
        (Parametres Skybox), hors colis ignores par l'utilisateur courant."""
        if not self.env.user._is_internal():
            return {'days': 0, 'alerts': []}
        days = self._alert_days()
        limit = datetime.utcnow() - timedelta(days=days)
        dismissed = set(self.sudo().search(
            [('user_id', '=', self.env.uid)]).picking_id.ids)
        locations = self.env['stock.location'].sudo().search([
            ('usage', '=', 'internal'), ('skybox_show_in_stock', '=', True)])
        alerts = []
        for location in locations:
            for item in location.skybox_stock_items or []:
                received = item.get('received_at')
                if not received or item['id'] in dismissed:
                    continue
                if datetime.strptime(received, '%Y-%m-%dT%H:%M:%SZ') > limit:
                    continue
                alerts.append({
                    'id': item['id'],
                    'tracking': item.get('tracking') or '',
                    'client': item.get('client') or '',
                    'received_at': received,
                    'zone': location.name,
                })
        alerts.sort(key=lambda a: a['received_at'])
        return {'days': days, 'alerts': alerts}

    @api.model
    def skybox_dismiss(self, picking_ids):
        """"Ne plus me rappeler" pour ces colis (utilisateur courant)."""
        ids = {int(i) for i in picking_ids or []}
        if not ids:
            return True
        existing = set(self.sudo().search([
            ('user_id', '=', self.env.uid), ('picking_id', 'in', list(ids)),
        ]).picking_id.ids)
        valid = set(self.env['stock.picking'].sudo().browse(list(ids)).exists().ids)
        self.sudo().create([
            {'user_id': self.env.uid, 'picking_id': pid}
            for pid in valid - existing
        ])
        return True
