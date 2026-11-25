# -*- coding: utf-8 -*-
from odoo import api, fields, models

STOCK_FLAGS_INIT_PARAM = 'skybox.stock_flags_init'
STOCK_ALERT_DAYS_PARAM = 'skybox.stock_alert_days'
STOCK_ALERT_DAYS_DEFAULT = 25
# Anciennete des colis (couleurs et compteurs du menu Stock) : recent avant
# WARN jours, a surveiller avant OLD jours, ancien au-dela.
STOCK_WARN_DAYS_PARAM = 'skybox.stock_warn_days'
STOCK_WARN_DAYS_DEFAULT = 7
STOCK_OLD_DAYS_PARAM = 'skybox.stock_old_days'
STOCK_OLD_DAYS_DEFAULT = 30


class StockLocation(models.Model):
    _inherit = 'stock.location'

    # --- Menu Stock : contenu des emplacements ---------------------------
    skybox_show_in_stock = fields.Boolean(
        string="Afficher dans Stock", copy=False,
        help="Emplacement affiche dans le menu Skybox > Stock, avec les "
             "colis qui y sont ranges.")
    skybox_stock_items = fields.Json(
        string="Colis en stock", compute='_compute_skybox_stock')
    skybox_stock_count = fields.Integer(
        string="Nombre de colis", compute='_compute_skybox_stock')
    skybox_alert_days = fields.Integer(
        string="Alerte colis anciens (jours)",
        compute='_compute_skybox_day_settings',
        help="Parametre Skybox : seuil (en jours) de la pastille d'alerte "
             "du menu Stock.")
    skybox_warn_days = fields.Integer(
        string="A surveiller a partir de (jours)",
        compute='_compute_skybox_day_settings')
    skybox_old_days = fields.Integer(
        string="Ancien a partir de (jours)",
        compute='_compute_skybox_day_settings')

    @api.model
    def _skybox_day_param(self, key, default):
        value = self.env['ir.config_parameter'].sudo().get_param(key, default)
        try:
            return int(value) or default
        except (TypeError, ValueError):
            return default

    def _compute_skybox_day_settings(self):
        """Seuils (jours) des Parametres Skybox > Stock, lus par le menu Stock."""
        alert = self._skybox_day_param(STOCK_ALERT_DAYS_PARAM, STOCK_ALERT_DAYS_DEFAULT)
        warn = self._skybox_day_param(STOCK_WARN_DAYS_PARAM, STOCK_WARN_DAYS_DEFAULT)
        old = self._skybox_day_param(STOCK_OLD_DAYS_PARAM, STOCK_OLD_DAYS_DEFAULT)
        for location in self:
            location.skybox_alert_days = alert
            location.skybox_warn_days = warn
            location.skybox_old_days = old

    def _compute_skybox_stock(self):
        """Colis ranges (reception au statut Stored) dans chaque emplacement,
        hors colis deja preleves ou expedies, avec leurs produits et leur
        date de reception."""
        Picking = self.env['stock.picking'].sudo()
        pickings = Picking.search([
            ('picking_type_code', '=', 'incoming'),
            ('skybox_status', '=', 'stored'),
            ('skybox_past', '=', False),
            ('state', '!=', 'cancel'),
            ('location_dest_id', 'in', self.ids),
        ]) if self.ids else Picking
        tracking_numbers = [t for t in pickings.mapped('tracking_number') if t]
        picked, parcels = set(), {}
        if tracking_numbers:
            lower = [t.lower() for t in tracking_numbers]
            lines = self.env['skybox.preparation.order.line'].sudo().search([
                ('pick_state', '=', 'PICKED'),
                ('order_id.is_group', '=', False),
                ('order_id.state', '!=', 'cancelled'),
                ('tracking_number', 'in', tracking_numbers),
            ])
            picked = {(l.tracking_number or '').lower() for l in lines}
            for parcel in self.env['skybox.parcel'].sudo().search(
                    [('tracking_number', 'in', tracking_numbers)]):
                key = (parcel.tracking_number or '').lower()
                if key in lower:
                    parcels.setdefault(key, parcel)
        by_location = {}
        for picking in pickings.sorted(lambda p: p.id):
            key = (picking.tracking_number or '').lower()
            if key and key in picked:
                continue
            received = picking.history_ids.filtered(
                lambda h: h.action == 'received').sorted('date')[:1].date
            received = received or picking.create_date
            parcel = parcels.get(key)
            products = [{
                'name': (item.description or '/').strip(),
                'qty': item.quantity,
            } for item in parcel.line_ids] if parcel else []
            by_location.setdefault(picking.location_dest_id.id, []).append({
                'id': picking.id,
                'tracking': picking.tracking_number or picking.name,
                'client': (picking.client_id or parcel and parcel.partner_id
                           or picking.partner_id).display_name or '',
                'received_at': received.strftime('%Y-%m-%dT%H:%M:%SZ')
                if received else False,
                'products': products,
            })
        for location in self:
            items = sorted(by_location.get(location.id, []),
                           key=lambda i: i['received_at'] or '')
            location.skybox_stock_items = items
            location.skybox_stock_count = len(items)

    @api.model
    def web_search_read(self, domain, specification, offset=0, limit=None,
                        order=None, count_limit=None):
        """Menu Stock : emplacements tries par nombre de colis (le plus
        rempli d'abord), puis par nom. Le nombre de colis est calcule, il ne
        peut pas servir de tri SQL : on trie ici puis on pagine."""
        if not self.env.context.get('skybox_stock_sort'):
            return super().web_search_read(
                domain, specification, offset=offset, limit=limit,
                order=order, count_limit=count_limit)
        locations = self.search(domain)
        ordered = locations.sorted(
            lambda l: (-l.skybox_stock_count, l.complete_name or ''))
        page = ordered[offset:offset + limit] if limit else ordered[offset:]
        result = super().web_search_read(
            [('id', 'in', page.ids)], specification, limit=None)
        rank = {rid: i for i, rid in enumerate(page.ids)}
        result['records'].sort(key=lambda r: rank.get(r['id'], 0))
        result['length'] = len(locations)
        return result

    @api.model
    def _skybox_init_stock_flags(self):
        """Une seule fois : affiche dans Stock les emplacements sous le
        stock des entrepots (WH/Stock/...)."""
        params = self.env['ir.config_parameter'].sudo()
        if params.get_param(STOCK_FLAGS_INIT_PARAM):
            return
        stocks = self.env['stock.warehouse'].search([]).mapped('lot_stock_id')
        if stocks:
            self.search([
                ('usage', '=', 'internal'),
                ('id', 'child_of', stocks.ids),
                ('id', 'not in', stocks.ids),
            ]).write({'skybox_show_in_stock': True})
        params.set_param(STOCK_FLAGS_INIT_PARAM, '1')

    def _skybox_barcode_candidate(self):
        """Code-barres = nom de l'emplacement ; nom complet si deja pris."""
        self.ensure_one()
        name = (self.name or '').strip()
        if not name:
            return False
        taken = self.with_context(active_test=False).search_count([
            ('id', '!=', self.id),
            ('barcode', '=', name),
            ('company_id', '=', self.company_id.id),
        ])
        return self.complete_name if taken else name

    def _skybox_fill_barcode(self, only_empty=True):
        for loc in self.filtered(lambda l: l.usage == 'internal'):
            if only_empty and loc.barcode:
                continue
            barcode = loc._skybox_barcode_candidate()
            if barcode and barcode != loc.barcode:
                super(StockLocation, loc).write({'barcode': barcode})

    @api.model_create_multi
    def create(self, vals_list):
        locations = super().create(vals_list)
        locations._skybox_fill_barcode()
        return locations

    def write(self, vals):
        if 'name' not in vals or 'barcode' in vals:
            return super().write(vals)
        # Barcode encore "automatique" (vide ou = ancien nom) -> suit le nouveau nom
        auto = self.filtered(
            lambda l: not l.barcode or l.barcode in (l.name, l.complete_name))
        res = super().write(vals)
        auto._skybox_fill_barcode(only_empty=False)
        return res

    def _skybox_position(self):
        """Position Skybox d'un emplacement, d'apres l'arborescence sous le
        stock de l'entrepot : WH/Stock/<zone>/<allee>/<rack>/<bin>.
        Le dernier niveau est toujours le locationCode (code-barres, sinon
        nom) ; les niveaux au-dessus donnent zoneCode, aisleCode, rackCode.
        Ex. WH/Stock/ZONE-A/A01/R03/BIN-04 -> ZONE-A / A01 / R03 / BIN-04 ;
        WH/Stock/Zone A1 -> locationCode "Zone A1"."""
        self.ensure_one()
        stock = self.warehouse_id.lot_stock_id
        chain, loc = [], self
        while loc and loc != stock and loc.usage == 'internal':
            chain.insert(0, loc)
            loc = loc.location_id
        if not chain:
            chain = [self]
        leaf, parents = chain[-1], chain[:-1]
        position = {'locationCode': leaf.barcode or leaf.name}
        for key, parent in zip(('zoneCode', 'aisleCode', 'rackCode'), parents[-3:]):
            position[key] = parent.name
        return position

    @api.model
    def _skybox_init_barcodes(self):
        """Remplit le code-barres des emplacements internes existants."""
        self.with_context(active_test=False).search([
            ('usage', '=', 'internal'), ('barcode', '=', False),
        ])._skybox_fill_barcode()
