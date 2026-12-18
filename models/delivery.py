# -*- coding: utf-8 -*-
"""Livraison Odoo (WH/OUT/xxxxx) creee a chaque remise de cartons au
transporteur (handover de l'app mobile) : bon de livraison standard qui
regroupe les cartons remis ensemble (Expedition > Livraisons)."""
from odoo import api, fields, models


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    skybox_carton_ids = fields.One2many(
        'skybox.expedition.carton', 'delivery_id', string="Cartons", readonly=True)
    skybox_carton_count = fields.Integer(
        string="Cartons", compute='_compute_skybox_carton_count', store=True)
    skybox_carton_parcel_count = fields.Integer(
        string="Parcels shipped", compute='_compute_skybox_carton_count', store=True)

    @api.depends('skybox_carton_ids', 'skybox_carton_ids.line_ids')
    def _compute_skybox_carton_count(self):
        for picking in self:
            picking.skybox_carton_count = len(picking.skybox_carton_ids)
            picking.skybox_carton_parcel_count = len(picking.skybox_carton_ids.line_ids)


class SkyboxExpeditionCarton(models.Model):
    _inherit = 'skybox.expedition.carton'

    delivery_id = fields.Many2one(
        'stock.picking', string="Delivery", readonly=True, copy=False,
        index=True, ondelete='set null',
        help="Odoo delivery (WH/OUT) of the handover that shipped this carton.")

    def _create_delivery(self, courier, user, date=None):
        """Cree la livraison Odoo (type Livraisons de l'entrepot, reference
        WH/OUT/xxxxx) des cartons `self`, remis ensemble a `courier`.
        Validee d'office : les cartons sont deja partis."""
        if not self:
            return self.env['stock.picking']
        ptype = self.env['stock.picking.type'].sudo().search([
            ('code', '=', 'outgoing'),
            ('company_id', 'in', (self.env.company.id, False)),
        ], order='sequence, id', limit=1)
        date = date or fields.Datetime.now()
        picking = self.env['stock.picking'].sudo().create({
            'picking_type_id': ptype.id,
            'location_id': ptype.default_location_src_id.id,
            'location_dest_id': ptype.default_location_dest_id.id,
            'origin': courier.name,
            'courier_id': courier.id,
            'user_id': user.id,
            'scheduled_date': date,
        })
        self.sudo().write({'delivery_id': picking.id})
        # Pas de mouvement de stock (les colis ne sont pas des articles) :
        # la livraison est marquee faite a la date de remise.
        picking.write({'state': 'done', 'date_done': date})
        picking.message_post(body="Remise au transporteur %s : %s carton(s) (%s)." % (
            courier.name, len(self), ", ".join(self.mapped('name'))))
        return picking

    def _handover(self, courier, user):
        res = super()._handover(courier, user)
        self._create_delivery(courier, user, self[:1].shipped_at)
        return res
