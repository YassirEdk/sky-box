# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class StockQuantPackage(models.Model):
    _inherit = 'stock.quant.package'

    # Type de bag (parametrable : voir skybox.bag.type).
    skybox_bag_type_id = fields.Many2one(
        comodel_name='skybox.bag.type', string="Bag type",
        index=True, ondelete='set null',
    )

    # Commandes encore dans le bag : receptions pas encore stockees
    # (Receipt, ou Processed par Skybox ; toujours en entree / WH/Input).
    skybox_order_ids = fields.One2many(
        comodel_name='stock.picking', inverse_name='bag',
        string="Orders in the bag",
        domain=[('skybox_status', 'in', ('receipt', 'processed'))],
    )
    skybox_prealerte_ids = fields.One2many(
        comodel_name='skybox.prealerte', inverse_name='bag_id',
        string="Pre-alerts in the bag",
    )
    skybox_order_count = fields.Integer(
        string="Items", compute='_compute_skybox_order_count',
    )

    # Colis mis dans ce bag pour le picking (ex. PICKING-01, bouton "Mettre
    # dans un bag" du batch) ; ils en sortent a l'emballage (Packed). Lignes
    # des ordres Skybox seulement (pas celles du batch, qui sont des copies :
    # pas de double compte).
    skybox_picking_line_ids = fields.One2many(
        comodel_name='skybox.preparation.order.line', inverse_name='picking_bag_id',
        string="Picking parcels",
        domain=[('order_id.is_batch', '=', False),
                ('order_id.state', 'not in', ('dispatched', 'cancelled'))],
    )
    skybox_article_count = fields.Integer(
        string="Items (reception + picking)",
        compute='_compute_skybox_order_count',
    )

    @api.depends('skybox_order_ids', 'skybox_picking_line_ids')
    def _compute_skybox_order_count(self):
        for bag in self:
            bag.skybox_order_count = len(bag.skybox_order_ids)
            bag.skybox_article_count = (len(bag.skybox_order_ids)
                                        + len(bag.skybox_picking_line_ids))

    # --- Ouverture / fermeture ---
    # Un bag est ferme par defaut. Cycle :
    #   reception (app mobile) : l'agent l'ouvre (open), y recoit les colis,
    #     puis le ferme ;
    #   traitement (backoffice Skybox) : Skybox scanne le bag ferme
    #     (processing), recupere ses colis, les traite, puis le referme.
    # Skybox ne peut pas traiter un bag ouvert en reception.
    skybox_open_state = fields.Selection(
        selection=[('closed', "Closed"),
                   ('open', "Open (reception)"),
                   ('processing', "Open (processing)")],
        string="Bag state", default='closed', required=True, index=True,
    )
    skybox_opened_at = fields.Datetime(string="Opened on", readonly=True)
    skybox_opened_by = fields.Many2one(
        comodel_name='res.users', string="Opened by", readonly=True)
    skybox_closed_at = fields.Datetime(string="Closed on", readonly=True)
    skybox_closed_by = fields.Many2one(
        comodel_name='res.users', string="Closed by", readonly=True)
    # Affichage : agent mobile, sinon operateur du backoffice Skybox.
    skybox_opened_by_label = fields.Char(
        string="Opened by", compute='_compute_skybox_open_labels')
    skybox_closed_by_label = fields.Char(
        string="Closed by", compute='_compute_skybox_open_labels')

    @api.depends('skybox_opened_by', 'skybox_closed_by', 'skybox_opened_at',
                 'skybox_closed_at', 'skybox_started_by', 'skybox_completed_by')
    def _compute_skybox_open_labels(self):
        for bag in self:
            if bag.skybox_opened_by:
                bag.skybox_opened_by_label = bag.skybox_opened_by.name
            elif bag.skybox_opened_at:
                bag.skybox_opened_by_label = "Shiplik : %s" % (
                    bag.skybox_started_by or '-')
            else:
                bag.skybox_opened_by_label = False
            if bag.skybox_closed_by:
                bag.skybox_closed_by_label = bag.skybox_closed_by.name
            elif bag.skybox_closed_at:
                bag.skybox_closed_by_label = "Shiplik : %s" % (
                    bag.skybox_completed_by or '-')
            else:
                bag.skybox_closed_by_label = False

    # Reception mobile en cours / derniere reception du bag (reference
    # commune a tous les colis recus dans le bag).
    skybox_reception_id = fields.Many2one(
        comodel_name='skybox.reception', string="Reception", readonly=True,
        copy=False, ondelete='set null')

    def _skybox_current_reception(self, picking_type=None):
        """Reference de reception du bag, liee a une ouverture : elle est
        fermee avec le bag ; chaque reouverture cree une nouvelle reference
        (numero standard du type Reception, ex. WH/IN/00012)."""
        self.ensure_one()
        reception = self.skybox_reception_id
        if not reception or reception.state != 'open':
            reception = self.env['skybox.reception'].sudo().create({
                'bag_id': self.id,
                'user_id': self.env.user.id,
                'picking_type_id': picking_type.id if picking_type else False,
                'company_id': (picking_type.company_id.id if picking_type
                               else self.env.company.id),
            })
            self.sudo().skybox_reception_id = reception
        return reception

    def _skybox_open(self, picking_type=None):
        """Ouvre le bag ; l'utilisateur courant (env.user) est l'agent."""
        self.write({
            'skybox_open_state': 'open',
            'skybox_opened_at': fields.Datetime.now(),
            'skybox_opened_by': self.env.user.id,
        })
        for bag in self:
            bag._skybox_current_reception(picking_type)

    def _skybox_close(self):
        """Ferme le bag ; l'utilisateur courant (env.user) est l'agent."""
        self.write({
            'skybox_open_state': 'closed',
            'skybox_closed_at': fields.Datetime.now(),
            'skybox_closed_by': self.env.user.id,
        })
        self.mapped('skybox_reception_id').filtered(
            lambda r: r.state == 'open').sudo().write({
                'state': 'closed', 'close_date': fields.Datetime.now()})
        # Evenements Skybox refuses tant que le bag etait ouvert : retraites.
        self.env['skybox.event'].sudo()._schedule_bag_reprocess(self.mapped('name'))

    def _skybox_open_processing(self, operator=None, session_id=None):
        """Ouvre le bag pour le traitement Skybox (scan backoffice)."""
        now = fields.Datetime.now()
        vals = {
            'skybox_open_state': 'processing',
            'skybox_opened_at': now,
            'skybox_opened_by': False,
            'skybox_started_at': now,
            'skybox_started_by': operator or False,
        }
        if session_id:
            vals['skybox_session_id'] = session_id
        self.write(vals)

    def _skybox_close_processing(self, operator=None):
        """Referme le bag a la fin du traitement Skybox."""
        now = fields.Datetime.now()
        self.write({
            'skybox_open_state': 'closed',
            'skybox_closed_at': now,
            'skybox_closed_by': False,
            'skybox_completed_at': now,
            'skybox_completed_by': operator or False,
        })

    def _skybox_backoffice_dict(self):
        """Etat du bag et colis a traiter, renvoyes au backoffice Skybox."""
        self.ensure_one()

        def iso(value):
            return value.strftime('%Y-%m-%dT%H:%M:%SZ') if value else None

        parcels = [{
            'trackingNumber': p['tracking_number'],
            'partnerReference': p['reference'],
            'status': p['status'],
            'preAlert': p['prealerte'],
            'suiteNumber': p['suite_number'],
            'customer': p['client'],
            'courier': p['courier'],
            'weightKg': p['weight_kg'],
            'lengthCm': p['length_cm'],
            'widthCm': p['width_cm'],
            'heightCm': p['height_cm'],
        } for p in self._skybox_bag_contents()]
        return {
            'bagCode': self.name,
            'state': self.skybox_open_state,
            'openedAt': iso(self.skybox_opened_at),
            'openedBy': self.skybox_started_by or None,
            'closedAt': iso(self.skybox_closed_at),
            'sessionId': self.skybox_session_id or None,
            'count': len(parcels),
            'parcels': parcels,
        }

    def _skybox_state_dict(self):
        """Etat du bag renvoye a l'app mobile."""
        self.ensure_one()
        return {
            'bag': self.name,
            'bag_id': self.id,
            'state': self.skybox_open_state,
            'opened_at': fields.Datetime.to_string(self.skybox_opened_at) or None,
            'opened_by': self.skybox_opened_by_label or None,
            'opened_by_id': self.skybox_opened_by.id or None,
            'closed_at': fields.Datetime.to_string(self.skybox_closed_at) or None,
            'closed_by': self.skybox_closed_by_label or None,
            'closed_by_id': self.skybox_closed_by.id or None,
            'count': self.skybox_order_count,
            'reception': self.skybox_reception_id.name or None,
            'reception_id': self.skybox_reception_id.id or None,
        }

    def _skybox_parcels(self):
        """Colis deja recus dans le bag (app mobile : reprise d'un bag
        ouvert, meme format que /skybox/api/bags)."""
        self.ensure_one()
        prealertes = {(pre.tracking_number or '').lower(): pre
                      for pre in self.skybox_prealerte_ids}
        return [self._skybox_colis_dict(
            prealertes.get((p.tracking_number or '').lower(), False), p)
            for p in self.skybox_order_ids.sorted('id')]

    def _skybox_other_open_bag(self, user):
        """Autre bag deja ouvert en reception par cet agent (un seul a la fois)."""
        return self.search([
            ('skybox_open_state', '=', 'open'),
            ('skybox_opened_by', '=', user.id),
            ('id', 'not in', self.ids),
        ], limit=1)

    def action_skybox_open(self):
        bags = self.filtered(lambda b: b.skybox_open_state == 'closed')
        other = bags._skybox_other_open_bag(self.env.user)
        if other or len(bags) > 1:
            raise UserError(_(
                "Only one open bag at a time: close bag %s first.",
                other.name or bags[0].name))
        bags._skybox_open()

    def action_skybox_close(self):
        self.filtered(lambda b: b.skybox_open_state != 'closed')._skybox_close()

    # --- Suivi Skybox (BAG_COMPLETED / bagProgress) ---
    skybox_bag_status = fields.Char(string="Shiplik status")
    skybox_session_id = fields.Char(string="Session Shiplik")
    skybox_warehouse_code = fields.Char(string="Shiplik warehouse code")
    skybox_detail_level = fields.Char(string="Detail level")
    skybox_started_at = fields.Datetime(string="Processing start")
    skybox_started_by = fields.Char(string="Starts with")
    skybox_completed_at = fields.Datetime(string="Processing end")
    skybox_completed_by = fields.Char(string="Done by")
    skybox_expected = fields.Integer(string="Expected")
    skybox_processed = fields.Integer(string="Processed")
    skybox_set_aside = fields.Integer(string="Set aside")
    skybox_missing = fields.Integer(string="Missing")
    skybox_unexpected_kept = fields.Integer(string="Unexpected kept")
    skybox_unexpected_set_aside = fields.Integer(string="Unexpected set aside")
    skybox_pending_identification = fields.Integer(string="Waiting for identification")
    skybox_remaining = fields.Integer(string="Remaining")
    skybox_remaining_tracking_numbers = fields.Text(string="Remaining trackings")
    skybox_parcels_json = fields.Text(string="Parcel (Shiplik JSON)")
    skybox_last_event_id = fields.Char(string="Last eventId")

    @api.model
    def _skybox_find(self, code):
        """Bag par son nom (code Skybox). Les API (evenements Skybox, app
        mobile) ne creent jamais de bag : les bags se creent dans Odoo
        (Bags / Types de bag). Bag inconnu -> recordset vide."""
        code = (code or '').strip()
        if not code:
            return self.browse()
        return self.search([('name', '=ilike', code)], limit=1)

    def _skybox_bag_contents(self):
        """Colis presents dans le bag (pour le scan de l'app mobile) :
        prealertes affectees au bag + receptions encore dans le bag (Receipt
        ou Processed). Un colis stocke ou annule (sorti du bag) n'est pas
        renvoye."""
        self.ensure_one()
        Picking = self.env['stock.picking']
        receipts = Picking.search([
            ('picking_type_code', '=', 'incoming'),
            ('bag', '=', self.id),
            ('skybox_status', 'in', ('receipt', 'processed')),
            ('state', '!=', 'cancel'),
        ])
        by_tracking = {(p.tracking_number or '').lower(): p for p in receipts}
        result, seen = [], set()

        for pre in self.skybox_prealerte_ids:
            key = (pre.tracking_number or '').lower()
            picking = by_tracking.get(key) or Picking.search([
                ('picking_type_code', '=', 'incoming'),
                ('tracking_number', '=ilike', pre.tracking_number or ''),
                ('state', '!=', 'cancel'),
            ], limit=1)
            if picking and picking.skybox_status in ('stored', 'canceled'):
                continue  # stocke / annule : plus dans le bag
            seen.add(key)
            result.append(self._skybox_colis_dict(pre, picking))

        for key, picking in by_tracking.items():
            if key not in seen:
                result.append(self._skybox_colis_dict(False, picking))
        return result

    @api.model
    @api.model
    def _skybox_picked_trackings(self, trackings):
        """Trackings (en minuscules) deja preleves (Picked / abime) dans un
        ordre de preparation non annule : ces colis ne sont plus a ranger."""
        trackings = [t for t in trackings if t]
        if not trackings:
            return set()
        lines = self.env['skybox.preparation.order.line'].sudo().search([
            ('tracking_number', 'in', trackings),
            ('pick_state', 'in', ('PICKED', 'DAMAGED')),
            ('order_id.state', '!=', 'cancelled'),
        ])
        return {(t or '').lower() for t in lines.mapped('tracking_number')}

    @api.model
    def _skybox_unknown_bag_trackings(self, trackings):
        """Trackings (minuscules) dont le bag de destination envoye par Skybox
        n'existe pas dans Odoo."""
        trackings = [t for t in trackings if t]
        if not trackings:
            return set()
        parcels = self.env['skybox.parcel'].sudo().search([
            ('tracking_number', 'in', trackings),
            ('destination_bag_code', '!=', False),
            ('destination_bag_id', '=', False),
        ])
        return {(t or '').lower() for t in parcels.mapped('tracking_number')}

    def _skybox_bags_to_store(self, bag=None):
        """Bags a ranger (app mobile) : bags dont des colis ont ete traites
        par Skybox (Processed) et ne sont pas encore stockes, avec ces colis.
        bag : limiter a ce bag."""
        domain = [
            ('picking_type_code', '=', 'incoming'),
            ('skybox_status', '=', 'processed'),
            ('bag', '!=', False),
            ('state', '!=', 'cancel'),
        ]
        if bag:
            domain.append(('bag', '=', bag.id))
        pickings = self.env['stock.picking'].search(domain, order='bag, id')
        # Colis deja preleves dans un ordre de preparation : plus a ranger.
        picked = self._skybox_picked_trackings(pickings.mapped('tracking_number'))
        # Bag de destination donne par Skybox mais inconnu d'Odoo : le colis
        # n'est pas reellement dans ce bag, il n'est pas propose au rangement.
        lost = self._skybox_unknown_bag_trackings(pickings.mapped('tracking_number'))
        pickings = pickings.filtered(
            lambda p: (p.tracking_number or '').lower() not in picked | lost)
        result = []
        for bag in pickings.mapped('bag'):
            prealertes = {(pre.tracking_number or '').lower(): pre
                          for pre in bag.skybox_prealerte_ids}
            parcels = [bag._skybox_colis_dict(
                prealertes.get((p.tracking_number or '').lower(), False), p)
                for p in pickings.filtered(lambda p, b=bag: p.bag == b)]
            result.append({
                'bag': bag.name,
                'bag_id': bag.id,
                'skybox_status': bag.skybox_bag_status or None,
                'state': bag.skybox_open_state,
                'count': len(parcels),
                'parcels': parcels,
            })
        return result

    @api.model
    def _skybox_colis_dict(self, prealerte, picking):
        partner = (prealerte.partner_id if prealerte else False) or (
            picking.client_id if picking else False)
        return {
            'tracking_number': (prealerte.tracking_number if prealerte
                                else picking.tracking_number),
            'prealerte': prealerte.name if prealerte else None,
            'prealerte_id': prealerte.id if prealerte else None,
            'processing_state': prealerte.processing_state if prealerte else None,
            'skybill': (prealerte.skybill if prealerte else None) or None,
            'suite_number': ((prealerte.suite_number if prealerte else None)
                             or (picking.suite_number if picking else None)
                             or None),
            'client': partner.name if partner else None,
            'courier': ((prealerte.courier_id.name if prealerte else None)
                        or (picking.courier_id.name if picking else None)
                        or None),
            'weight_kg': prealerte.matched_weight if prealerte else None,
            'length_cm': prealerte.length_cm if prealerte else None,
            'width_cm': prealerte.width_cm if prealerte else None,
            'height_cm': prealerte.height_cm if prealerte else None,
            'picking_id': picking.id if picking else None,
            'reference': picking.name if picking else None,
            'reception': (picking.skybox_reception_id.name or None) if picking else None,
            'status': picking.skybox_status if picking else None,
        }
