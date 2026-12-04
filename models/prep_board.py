# -*- coding: utf-8 -*-
"""Tableau "Ordres de preparation" : une carte par batch tant qu'il a des
colis a preparer (colonnes Nouveau -> Picked), puis une carte PAR COLIS des
qu'il est emballe (etiquette Express imprimee) : colonnes Packed -> Pret a
expedier. Un colis emballe sort de son batch ; un batch dont tous les colis
sont sortis disparait du tableau (il reste consultable : Track order). Les colis expedies sont dans Past orders."""
from odoo import api, fields, models, tools

STATES = [
    ('new', "New"), ('picking', "Picking"), ('picked', "Picked"),
    ('packed', "Packed"), ('ready', "Ready to ship"),
]


class SkyboxPrepBoard(models.Model):
    _name = 'skybox.prep.board'
    _description = "Preparation orders board"
    _auto = False
    _order = 'sequence, date desc, id desc'

    kind = fields.Selection([('batch', "Batch"), ('parcel', "Packed parcel")],
                            string="Type", readonly=True)
    state = fields.Selection(STATES, string="Status", readonly=True,
                             group_expand='_read_group_state')
    sequence = fields.Integer(readonly=True)
    name = fields.Char(string="Batch / parcels", readonly=True)
    order_id = fields.Many2one('skybox.preparation.order', string="Order", readonly=True)
    line_id = fields.Many2one('skybox.preparation.order.line', string="Parcels", readonly=True)
    order_name = fields.Char(string="Order (PO)", readonly=True)
    skybill = fields.Char(string="Skybill", readonly=True)
    express_tracking = fields.Char(string="Express tracking", readonly=True)
    partner_id = fields.Many2one('res.partner', string="Customer", readonly=True)
    ship_to_city = fields.Char(string="City", readonly=True)
    agent_id = fields.Many2one('res.users', string="Picker", readonly=True)
    priority = fields.Char(string="Priority", readonly=True)
    parcel_count = fields.Integer(string="Parcels", readonly=True)
    picked_count = fields.Integer(string="Picked", readonly=True)
    weight = fields.Float(string="Weight (kg)", readonly=True, digits=(12, 3))
    fragile = fields.Boolean(string="Fragile", readonly=True)
    expedition_bag = fields.Char(string="Carton code", readonly=True)
    consolidated = fields.Boolean(
        string="Consolidated", readonly=True,
        help="Parcel of a multi-parcel order (consolidation): one card per parcel, with its rank in the order (1/2, 2/2...).")
    parcel_index = fields.Integer(string="Parcel rank", readonly=True)
    order_parcel_count = fields.Integer(string="Order parcels", readonly=True)
    date = fields.Datetime(string="Date", readonly=True)

    def init(self):
        tools.drop_view_if_exists(self.env.cr, self._table)
        self.env.cr.execute("""
            CREATE OR REPLACE VIEW %s AS (
            -- Batches qui ont encore des colis (Nouveau -> Picked)
            SELECT b.id * 10 + 1 AS id,
                   'batch' AS kind,
                   b.state AS state,
                   1 AS sequence,
                   b.name AS name,
                   b.id AS order_id,
                   NULL::integer AS line_id,
                   (SELECT string_agg(DISTINCT so.name, ', ')
                      FROM skybox_preparation_order_line bl
                      JOIN skybox_preparation_order so ON so.id = bl.source_order_id
                     WHERE bl.order_id = b.id) AS order_name,
                   NULL::varchar AS skybill,
                   NULL::varchar AS express_tracking,
                   NULL::integer AS partner_id,
                   NULL::varchar AS ship_to_city,
                   b.agent_id AS agent_id,
                   b.priority AS priority,
                   (SELECT count(*) FROM skybox_preparation_order_line bl
                     WHERE bl.order_id = b.id
                       AND NOT coalesce(bl.batch_left, false)) AS parcel_count,
                   (SELECT count(*) FROM skybox_preparation_order_line bl
                     WHERE bl.order_id = b.id AND bl.pick_state IS NOT NULL
                       AND NOT coalesce(bl.batch_left, false)) AS picked_count,
                   (SELECT coalesce(sum(bl.weight), 0) FROM skybox_preparation_order_line bl
                     WHERE bl.order_id = b.id
                       AND NOT coalesce(bl.batch_left, false)) AS weight,
                   EXISTS (SELECT 1 FROM skybox_preparation_order_line bl
                            WHERE bl.order_id = b.id AND bl.fragile) AS fragile,
                   NULL::varchar AS expedition_bag,
                   false AS consolidated,
                   0 AS parcel_index,
                   0 AS order_parcel_count,
                   coalesce(b.requested_at, b.create_date) AS date
              FROM skybox_preparation_order b
             WHERE b.is_batch
               AND b.state IN ('new', 'picking', 'picked')
               AND EXISTS (SELECT 1 FROM skybox_preparation_order_line bl
                            WHERE bl.order_id = b.id
                              AND NOT coalesce(bl.batch_left, false))

            UNION ALL

            -- Colis emballes (etiquette Express), une carte par colis
            SELECT l.id * 10 + 2,
                   'parcel',
                   CASE WHEN o.state = 'ready' OR l.carton_id IS NOT NULL
                        THEN 'ready' ELSE 'packed' END,
                   2,
                   l.tracking_number,
                   o.id,
                   l.id,
                   o.name,
                   coalesce(l.skybill_number, p.skybill_number),
                   coalesce(l.express_tracking_number,
                            CASE WHEN NOT EXISTS (
                                     SELECT 1 FROM skybox_preparation_order_line l2
                                      WHERE l2.order_id = o.id
                                        AND l2.express_tracking_number IS NOT NULL)
                                 THEN o.express_tracking_number END),
                   o.partner_id,
                   o.ship_to_city,
                   NULL::integer,
                   o.priority,
                   1,
                   1,
                   coalesce(l.weight, 0),
                   coalesce(l.fragile, false),
                   cb.name,
                   (upper(coalesce(o.order_type, '')) = 'CONSOLIDATION'
                    OR (SELECT count(*) FROM skybox_preparation_order_line lc
                         WHERE lc.order_id = o.id) > 1),
                   (SELECT count(*) FROM skybox_preparation_order_line lc
                     WHERE lc.order_id = o.id AND lc.id <= l.id
                       AND coalesce(lc.pick_state, '') != 'MISSING')::integer,
                   (SELECT count(*) FROM skybox_preparation_order_line lc
                     WHERE lc.order_id = o.id
                       AND coalesce(lc.pick_state, '') != 'MISSING')::integer,
                   coalesce(l.express_date, o.write_date)
              FROM skybox_preparation_order_line l
              JOIN skybox_preparation_order o ON o.id = l.order_id
              LEFT JOIN skybox_parcel p ON p.id = l.parcel_id
              LEFT JOIN skybox_expedition_carton cb ON cb.id = l.carton_id
             WHERE NOT coalesce(o.is_batch, false)
               AND NOT coalesce(o.is_group, false)
               AND o.state NOT IN ('dispatched', 'cancelled')
               AND coalesce(l.pick_state, '') != 'MISSING'
               AND (l.express_tracking_number IS NOT NULL
                    OR o.state IN ('packed', 'ready'))
            )
        """ % self._table)

    @api.model
    def _read_group_state(self, states, domain):
        return [key for key, _label in STATES]

    def action_open(self):
        """Clic : ouvre le batch, ou l'ordre du colis."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'res_model': 'skybox.preparation.order',
            'res_id': self.order_id.id,
            'view_mode': 'form',
            'target': 'current',
        }
