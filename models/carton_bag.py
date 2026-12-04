# -*- coding: utf-8 -*-
"""Emballage carton -> bags -> colis (app mobile).

Flux : nouveau carton (code CTN-xxxxx genere) -> ouverture d'un bag dans le
carton -> scan des colis du bag (etiquette Express imprimee, colis ajoute au
carton) -> fermeture du bag -> autre bag... -> fermeture du carton (poids
calcule automatiquement, envoi au backoffice).
Un carton contient plusieurs bags ; un seul bag ouvert a la fois par carton.
Les colis d'un meme bag peuvent partir dans plusieurs cartons."""
from odoo import api, fields, models


class SkyboxCartonBag(models.Model):
    """Passage d'un bag dans un carton (ouvert -> ferme)."""
    _name = 'skybox.carton.bag'
    _description = "Bag packed in a carton"
    _rec_name = 'bag_id'
    _order = 'id'

    carton_id = fields.Many2one('skybox.expedition.carton', string="Carton",
                                required=True, index=True, ondelete='cascade')
    bag_id = fields.Many2one('stock.quant.package', string="Bag",
                             index=True, ondelete='set null')
    state = fields.Selection([('open', "Open"), ('closed', "Closed")],
                             string="Status", default='open', required=True)
    user_id = fields.Many2one('res.users', string="Agent",
                              default=lambda self: self.env.user)
    open_date = fields.Datetime(string="Opened on", default=fields.Datetime.now)
    close_date = fields.Datetime(string="Closed on")
    line_ids = fields.One2many('skybox.preparation.order.line', 'carton_bag_id',
                               string="Packed parcels")
    scanned_count = fields.Integer(string="Scanned parcels",
                                   compute='_compute_scanned_count')
    remaining_at_close = fields.Integer(
        string="Left in the bag",
        help="Bag parcels not scanned at closing (forced closing).")
    forced = fields.Boolean(string="Forced closing")

    @api.depends('line_ids')
    def _compute_scanned_count(self):
        for rec in self:
            rec.scanned_count = len(rec.line_ids)


class SkyboxExpeditionCarton(models.Model):
    _inherit = 'skybox.expedition.carton'

    bag_session_ids = fields.One2many('skybox.carton.bag', 'carton_id',
                                      string="Carton bags")

    def _current_bag_session(self):
        self.ensure_one()
        return self.bag_session_ids.filtered(lambda s: s.state == 'open')[:1]

    @api.model
    def _new_code(self):
        """Code carton genere : CTN-00042 (jamais un code deja utilise)."""
        Seq = self.env['ir.sequence'].sudo()
        for _i in range(50):
            code = Seq.next_by_code('skybox.expedition.carton')
            if not code:
                break
            if not self.search_count([('name', '=ilike', code)]):
                return code
        raise ValueError("Sequence des codes carton indisponible.")

    def _auto_weight(self):
        """Poids du carton = somme des poids des colis (poids de la ligne,
        sinon poids reel / taxable du colis traite par Skybox)."""
        self.ensure_one()
        return round(sum(
            l.weight or l.parcel_id.actual_weight or l.parcel_id.chargeable_weight or 0.0
            for l in self.line_ids), 3)


class SkyboxPreparationOrderLine(models.Model):
    _inherit = 'skybox.preparation.order.line'

    carton_bag_id = fields.Many2one(
        'skybox.carton.bag', string="Packing bag", index=True, copy=False,
        ondelete='set null', readonly=True,
        help="Bag the parcel was scanned from into its carton.")
