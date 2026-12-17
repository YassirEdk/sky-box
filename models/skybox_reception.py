# -*- coding: utf-8 -*-
from odoo import api, fields, models


class SkyboxReception(models.Model):
    """Reception mobile : une reference pour tous les colis recus dans un
    bag pendant son ouverture (ex. REC/2026/00012 = 3 colis du bag BAG001).
    Chaque colis garde sa propre reception Odoo (stock.picking) ; elles
    partagent cette reference.

    La reference est fermee avec le bag ; chaque reouverture du bag cree
    une nouvelle reference."""
    _name = 'skybox.reception'
    _description = "Reception (bag)"
    _inherit = ['mail.thread']
    _order = 'id desc'

    name = fields.Char(string="Reference", required=True, default="New",
                       copy=False, readonly=True, index=True)
    bag_id = fields.Many2one(comodel_name='stock.quant.package', string="Bag",
                             readonly=True, index=True, ondelete='set null')
    user_id = fields.Many2one(comodel_name='res.users', string="Agent",
                              readonly=True, default=lambda self: self.env.user)
    state = fields.Selection(
        selection=[('open', "Open"), ('closed', "Closed")],
        string="Status", default='open', required=True, readonly=True)
    open_date = fields.Datetime(string="Opened on", readonly=True,
                                default=fields.Datetime.now)
    close_date = fields.Datetime(string="Closed on", readonly=True)
    picking_ids = fields.One2many(comodel_name='stock.picking',
                                  inverse_name='skybox_reception_id',
                                  string="Received parcels", readonly=True)
    parcel_count = fields.Integer(string="Parcels", compute='_compute_parcel_count',
                                  store=True)
    picking_type_id = fields.Many2one(comodel_name='stock.picking.type',
                                      string="Operation type", readonly=True)
    company_id = fields.Many2one(comodel_name='res.company',
                                 default=lambda self: self.env.company)

    _sql_constraints = [
        ('name_uniq', 'unique(name)', "The reception reference must be unique."),
    ]

    @api.depends('picking_ids')
    def _compute_parcel_count(self):
        for rec in self:
            rec.parcel_count = len(rec.picking_ids)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('name') or vals['name'] == "New":
                # Reference Odoo standard du type Reception (ex. WH/IN/00012) ;
                # a defaut, sequence propre REC/2026/xxxxx.
                ptype = self.env['stock.picking.type'].browse(
                    vals.get('picking_type_id'))
                name = ptype.sequence_id.next_by_id() if ptype.sequence_id else False
                vals['name'] = name or self.env['ir.sequence'].next_by_code(
                    'skybox.reception') or "New"
        return super().create(vals_list)

    def _next_parcel_name(self):
        """Reference du prochain colis : <reception>-<n> (WH/IN/00012-1,
        -2, -3...), toujours unique meme si un colis a ete supprime."""
        self.ensure_one()
        Picking = self.env['stock.picking'].sudo().with_context(active_test=False)
        n = len(Picking.search([('skybox_reception_id', '=', self.id)])) + 1
        while Picking.search_count([('name', '=', "%s-%d" % (self.name, n))]):
            n += 1
        return "%s-%d" % (self.name, n)

    def action_view_pickings(self):
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.name,
            'res_model': 'stock.picking',
            'view_mode': 'list,form',
            # Liste des colis (avec "Matcher les prealertes").
            'views': [(self.env.ref('skybox_custom.view_skybox_receipts_picking_list').id, 'list'),
                      (False, 'form')],
            'search_view_id': self.env.ref('skybox_custom.view_skybox_receipts_search').id,
            'domain': [('skybox_reception_id', '=', self.id)],
        }
