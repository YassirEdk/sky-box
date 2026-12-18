# -*- coding: utf-8 -*-
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


class StockPicking(models.Model):
    _inherit = 'stock.picking'

    skybox_status = fields.Selection(
        selection=[
            ('receipt', "Receipt"),
            ('stored', "Stored"),
            ('processed', "Processed"),
            ('canceled', "Canceled"),
        ],
        string="Status", default='receipt', required=True, copy=False,
    )
    prealerte_status = fields.Selection(
        selection=[
            ('ready_to_match', "Ready to match"),
            ('matched', "Matched"),
            ('not_found', "Not found"),
        ],
        string="Pre-alerts", default='ready_to_match', required=True, copy=False,
    )
    tracking_number = fields.Char(string="Tracking number")
    suite_number = fields.Char(string="Customer suite")
    courier_id = fields.Many2one(
        comodel_name='skybox.courier', string="Carrier",
    )
    client_id = fields.Many2one(
        comodel_name='res.partner', string="Customer",
    )
    client_ref = fields.Char(string="Customer reference")
    bag = fields.Many2one(
        comodel_name='stock.quant.package', string="Bag",
    )
    notes = fields.Text(string="Notes")
    skybox_reception_id = fields.Many2one(
        comodel_name='skybox.reception', string="Reception", index=True,
        readonly=True, copy=False, ondelete='set null',
        help="Reference shared by the parcels received in the same bag (mobile app).")

    skybox_past = fields.Boolean(
        string="Done (Past orders)", index=True, copy=False, readonly=True,
        help="Shipped: the preparation order is finished, visible only in Past orders.")

    history_ids = fields.One2many(
        comodel_name='skybox.picking.history', inverse_name='picking_id',
        string="History",
    )
    history_count = fields.Integer(
        string="History", compute='_compute_history_count',
    )
    skybox_picked = fields.Boolean(
        string="Picked for an order", compute='_compute_skybox_picked',
        search='_search_skybox_picked',
        help="Parcel picked (PICKED) for a preparation order: no longer on the shelf.")

    @api.model
    def _skybox_picked_trackings(self):
        """Trackings preleves pour un ordre en cours (comme le tableau Stock)."""
        lines = self.env['skybox.preparation.order.line'].sudo().search([
            ('pick_state', '=', 'PICKED'),
            ('order_id.is_group', '=', False),
            ('order_id.state', '!=', 'cancelled'),
        ])
        return set(filter(None, lines.mapped('tracking_number')))

    def _compute_skybox_picked(self):
        picked = self._skybox_picked_trackings()
        for picking in self:
            picking.skybox_picked = picking.tracking_number in picked

    def _search_skybox_picked(self, operator, value):
        if operator not in ('=', '!='):
            raise UserError(_("Unsupported search on this field."))
        picked = list(self._skybox_picked_trackings())
        positive = (operator == '=') == bool(value)
        return [('tracking_number', 'in' if positive else 'not in', picked)]

    @api.depends('picking_type_id', 'partner_id')
    def _compute_location_id(self):
        """Odoo recalcule les emplacements d'une reception quand son
        partenaire change (ex. client ajoute par un PARCEL_UPDATED Skybox) :
        un colis deja range (Stored) repartirait en WH/Input. Ses
        emplacements actuels sont donc gardes."""
        stored = self.filtered(
            lambda p: p.skybox_status == 'stored' and p.location_dest_id)
        kept = {p.id: (p.location_id, p.location_dest_id) for p in stored}
        super()._compute_location_id()
        for picking in stored:
            picking.location_id, picking.location_dest_id = kept[picking.id]

    @api.depends('history_ids')
    def _compute_history_count(self):
        for picking in self:
            picking.history_count = len(picking.history_ids)

    def _skybox_parcel_info(self):
        """(tracking, code entrepot Skybox) de la reception."""
        self.ensure_one()
        parcel = self.env['skybox.parcel'].sudo().search(
            [('tracking_number', '=ilike', self.tracking_number or '')], limit=1)
        warehouse = self.picking_type_id.warehouse_id
        code = parcel.warehouse_code or warehouse.skybox_code or False
        return self.tracking_number, code

    def _skybox_movement(self, movement_type, to, from_=None, **extra):
        """Envoie un mouvement d'entrepot a Skybox pour ces receptions."""
        Movement = self.env['skybox.movement']
        for picking in self.filtered('tracking_number'):
            tracking, wh_code = picking._skybox_parcel_info()
            Movement._record(movement_type, tracking, to, from_,
                             warehouse_code=wh_code, picking_id=picking.id,
                             partner_reference=picking.name, **extra)

    def _skybox_store_movement(self, location, bag=False, was_stored=False,
                               old_location=False, note=False):
        """Rangement : STORED (premiere fois) ou LOCATION_TRANSFER."""
        if was_stored and old_location:
            self._skybox_movement('LOCATION_TRANSFER', location._skybox_position(),
                                  old_location._skybox_position(), notes=note)
        else:
            self._skybox_movement('STORED', location._skybox_position(),
                                  {'bagCode': bag.name} if bag else None,
                                  reason_code='PUTAWAY', notes=note)

    def _log_history(self, action, location=False, bag=False, note=False):
        """Ajoute une ligne d'historique (qui, quand, ou)."""
        self.env['skybox.picking.history'].create([{
            'picking_id': picking.id,
            'action': action,
            'user_id': self.env.user.id,
            'date': fields.Datetime.now(),
            'location_id': location.id if location else False,
            'bag_id': bag.id if bag else False,
            'note': note,
        } for picking in self])

    def action_view_history(self):
        """Bouton intelligent : ouvre l'historique de la reception."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': "Historique",
            'res_model': 'skybox.picking.history',
            'view_mode': 'list,form',
            'domain': [('picking_id', '=', self.id)],
            'context': {'default_picking_id': self.id},
        }

    @api.model_create_multi
    def create(self, vals_list):
        pickings = super().create(vals_list)
        note = self.env.context.get('skybox_history_note')
        for picking in pickings.filtered(
                lambda p: p.picking_type_code == 'incoming'):
            picking._log_history(
                'received', location=picking.location_dest_id,
                bag=picking.bag, note=note)
        # Colis recu -> date de reception sur la prealerte du meme tracking.
        numbers = [n for n in pickings.filtered(
            lambda p: p.picking_type_code == 'incoming').mapped('tracking_number') if n]
        if numbers:
            Prealerte = self.env['skybox.prealerte'].sudo()
            domain = ['|'] * (len(numbers) - 1) + [
                ('tracking_number', '=ilike', n) for n in numbers]
            Prealerte.search(domain)._fill_reception_date()
        return pickings

    def action_open_store(self):
        """Ouvre la fenetre 'Stored' (bag + emplacement de destination)."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': "Stored",
            'res_model': 'skybox.store.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_picking_id': self.id,
                'default_bag': self.bag.id,
                'default_location_dest_id': self.location_dest_id.id,
            },
        }

    def action_open_transfer(self):
        """Ouvre la fenetre de transfert vers un nouvel emplacement."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': "Transfert",
            'res_model': 'skybox.transfer.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_picking_id': self.id,
                'default_current_location_id': self.location_dest_id.id,
            },
        }

    def action_cancel(self):
        """Annulation : passe aussi le statut Skybox en 'canceled'."""
        res = super().action_cancel()
        incoming = self.filtered(lambda p: p.picking_type_code == 'incoming')
        incoming.write({'skybox_status': 'canceled'})
        incoming._log_history('canceled')
        return res

    def _get_courier(self, name):
        """Retourne (cree si absent) le transporteur par nom."""
        Courier = self.env['skybox.courier']
        courier = Courier.search([('name', '=ilike', name)], limit=1)
        if not courier:
            courier = Courier.create({'name': name})
        return courier

    def _apply_prealerte(self, prealerte):
        """Reprend toutes les infos de la prealerte sur la reception :
        client, suite, transporteur, notes et articles (lignes de mouvement)."""
        self.ensure_one()
        if not prealerte:
            return
        vals = {}
        if prealerte.partner_id:
            vals['client_id'] = prealerte.partner_id.id
            vals['client_ref'] = prealerte.partner_id.ref
            if not self.partner_id:
                vals['partner_id'] = prealerte.partner_id.id
        if prealerte.suite_number:
            vals['suite_number'] = prealerte.suite_number
        if prealerte.courier_id:
            vals['courier_id'] = prealerte.courier_id.id
        if prealerte.notes and not self.notes:
            vals['notes'] = prealerte.notes
        if vals:
            self.write(vals)

        # Articles declares -> lignes de mouvement de la reception.
        self._add_products(prealerte.line_ids)

    def _add_products(self, lines):
        """Ajoute les articles (description + quantite) comme lignes de
        mouvement de la reception ; produit cree s'il n'existe pas."""
        self.ensure_one()
        if self.state in ('done', 'cancel'):
            return
        Product = self.env['product.product']
        existing_products = self.move_ids_without_package.mapped('product_id')
        move_vals = []
        for line in lines:
            if not line.description:
                continue
            product = Product.search(
                [('name', '=ilike', line.description)], limit=1)
            if not product:
                product = Product.create({
                    'name': line.description,
                    'type': 'consu',
                    'is_storable': True,
                })
            if product in existing_products:
                continue
            existing_products |= product
            move_vals.append((0, 0, {
                'name': line.description,
                'product_id': product.id,
                'product_uom_qty': line.quantity or 1.0,
                'product_uom': product.uom_id.id,
                'location_id': self.location_id.id,
                'location_dest_id': self.location_dest_id.id,
            }))
        if move_vals:
            self.move_ids_without_package = move_vals

    def _match_prealertes(self):
        """Interroge l'API externe pour les receptions de self, cree les
        prealertes trouvees et met a jour le statut Prealertes
        (matched / not_found). Retourne la liste des details par tracking."""
        api_key_model = self.env['skybox.api.key']
        pickings = self.filtered(lambda p: p.tracking_number)
        numbers = list(dict.fromkeys(pickings.mapped('tracking_number')))
        if not numbers:
            return []

        picking_by_number = {}
        for picking in pickings:
            picking_by_number.setdefault(
                (picking.tracking_number or '').lower(), picking)

        keys = api_key_model.search([
            ('active', '=', True), ('url', '!=', False),
            ('api_type', '=', 'api_externe'),
        ])
        prealerte_model = self.env['skybox.prealerte']
        details = []
        for key in keys:
            result = key._check_receptions(numbers)
            if not result:
                continue
            for item in (result.get('results') or []):
                if not isinstance(item, dict):
                    continue
                prealerte = prealerte_model._create_from_check_result(item)
                status = item.get('status')
                pre_alert = item.get('preAlert') or {}
                picking = picking_by_number.get(
                    (item.get('trackingNumber') or '').lower())
                if picking:
                    if prealerte:
                        picking.prealerte_status = 'matched'
                        picking._apply_prealerte(prealerte)
                    elif status == 'ALREADY_PROCESSED':
                        picking.prealerte_status = 'matched'
                        suite = (item.get('suite') or {}).get('suiteNumber')
                        if suite:
                            picking.suite_number = suite
                        if pre_alert.get('courier'):
                            picking.courier_id = self._get_courier(
                                pre_alert['courier']).id
                    else:
                        picking.prealerte_status = 'not_found'
                details.append({
                    'tracking_number': item.get('trackingNumber'),
                    'status': status,
                    'message': item.get('message'),
                    'skybill': item.get('skybillNumber'),
                    'courier': pre_alert.get('courier'),
                    'declared_value': pre_alert.get('declaredValue') or 0.0,
                    'currency': pre_alert.get('currency'),
                    'prealerte_id': prealerte.id if prealerte else False,
                })
        return details

    def action_check_tn(self):
        """Bouton 'Match Prealertes' : matche les receptions selectionnees et
        ouvre le resume."""
        if not self.env['skybox.api.key'].search_count([
            ('active', '=', True), ('url', '!=', False),
            ('api_type', '=', 'api_externe'),
        ]):
            raise UserError(
                _("No active external API is configured (menu Configuration > API management)."))

        # Seules les receptions "Ready to match" partent au backoffice : les
        # "Not found" et "Matched" selectionnees sont ignorees.
        pickings = self.filtered(
            lambda p: p.tracking_number and p.prealerte_status == 'ready_to_match')
        if not pickings:
            raise UserError(_("No 'Ready to match' reception in the selection (Not found / Matched receptions are not sent)."))

        details = pickings._match_prealertes()
        created = sum(1 for d in details if d['prealerte_id'])
        wizard = self.env['skybox.check.tn.wizard'].create({
            'summary': "%s tracking(s) verifie(s), %s prealerte(s)." % (
                len(details), created),
            'line_ids': [(0, 0, {
                'tracking_number': d['tracking_number'],
                'status': d['status'],
                'message': d['message'],
                'skybill': d['skybill'],
                'courier': d['courier'],
                'declared_value': d['declared_value'],
                'currency': d['currency'],
                'prealerte_id': d['prealerte_id'],
            }) for d in details],
        })
        return {
            'type': 'ir.actions.act_window',
            'name': "Resultat Check TN",
            'res_model': 'skybox.check.tn.wizard',
            'view_mode': 'form',
            'res_id': wizard.id,
            'target': 'new',
        }

    def _prepare_local_prealerte_vals(self):
        """Valeurs d'une prealerte construite a partir de la reception
        (utilise quand le backoffice ne connait pas le tracking)."""
        self.ensure_one()
        track = self.env['skybox.tracking'].search(
            [('tracking_number', '=ilike', self.tracking_number)], limit=1)
        line_vals = [(0, 0, {
            'description': move.product_id.display_name or move.name or '/',
            'quantity': move.product_uom_qty or 1.0,
        }) for move in self.move_ids_without_package
            if move.state != 'cancel']
        return {
            'tracking_number': self.tracking_number,
            'suite_number': self.suite_number or track.suite_number,
            'courier_id': (self.courier_id or track.courier_id).id,
            'partner_id': (self.client_id or self.partner_id).id,
            'tracking_id': track.id,
            'matched_package_ref': self.name,
            'notes': self.notes,
            'line_ids': line_vals,
        }

    def action_create_prealerte(self):
        """Bouton 'Creer prealerte' : cree (ou retrouve) la prealerte de
        chaque reception a partir de ses propres infos, la rattache et passe
        la reception en 'matched'. Ouvre les prealertes concernees."""
        pickings = self.filtered(
            lambda p: p.picking_type_code == 'incoming' and p.tracking_number)
        if not pickings:
            raise UserError(_("No reception with a tracking number."))
        Prealerte = self.env['skybox.prealerte']
        prealertes = Prealerte.browse()
        for picking in pickings:
            prealerte = Prealerte.search(
                [('tracking_number', '=ilike', picking.tracking_number)],
                limit=1)
            if not prealerte:
                prealerte = Prealerte.create(
                    picking._prepare_local_prealerte_vals())
                prealerte.message_post(body="Prealerte creee depuis la "
                                            "reception %s." % picking.name)
            elif not prealerte.tracking_id:
                track = self.env['skybox.tracking'].search(
                    [('tracking_number', '=ilike', picking.tracking_number)],
                    limit=1)
                if track:
                    prealerte.tracking_id = track
            picking.prealerte_status = 'matched'
            prealertes |= prealerte
        action = {
            'type': 'ir.actions.act_window',
            'name': "Prealertes",
            'res_model': 'skybox.prealerte',
        }
        if len(prealertes) == 1:
            action.update(view_mode='form', res_id=prealertes.id)
        else:
            action.update(view_mode='list,form',
                          domain=[('id', 'in', prealertes.ids)])
        return action

    @api.model
    def _cron_match_prealertes(self):
        """Cron : matche les receptions dont le statut Prealertes est
        'ready_to_match' ou 'not_found'."""
        pickings = self.search([
            ('picking_type_code', '=', 'incoming'),
            ('tracking_number', '!=', False),
            ('prealerte_status', 'in', ('ready_to_match', 'not_found')),
        ])
        if not pickings:
            _logger.info("Skybox: aucune reception a matcher.")
            return
        pickings._match_prealertes()
