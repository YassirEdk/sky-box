# -*- coding: utf-8 -*-
import logging
from datetime import timedelta

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .skybox_event import (
    SkyboxEventRejected, format_skybox_datetime, parse_skybox_datetime,
    to_float, to_int)

_logger = logging.getLogger(__name__)

# Etapes de preparation, dans l'ordre (guide v2, section 11). On peut sauter
# des etapes, jamais revenir en arriere.
STEPS = [
    ('new', "New", None),
    ('picking', "Picking", 'PICKING'),
    ('picked', "Picked", 'PICKED'),
    ('packed', "Packed", 'PACKED'),
    ('ready', "Ready to ship", 'READY_FOR_DISPATCH'),
    ('dispatched', "Shipped", 'DISPATCHED'),
]

# Libelles de statut deja enregistres dans le suivi (chatter) : anciens
# libelles francais + libelles actuels (anglais / traduits en francais).
SHIPPED_LABELS = ("Expedie", "Shipped")
CANCELLED_LABELS = ("Annule", "Cancelled")
STEP_RANK = {key: rank for rank, (key, _label, _code) in enumerate(STEPS)}
STEP_CODE = {key: code for key, _label, code in STEPS if code}

STATUS_PATH = "/v1/integrations/wms/preparation-orders/%s/status"
CANCEL_PATH = "/v1/integrations/wms/preparation-orders/%s/cancellation"

# Zone ou se trouvent les colis preleves, selon l'etape atteinte (retour en
# stock quand l'ordre est annule apres le picking).
STEP_ZONE = {
    'picking': 'PICKING',
    'picked': 'PICKING',
    'packed': 'PACKING',
    'ready': 'STAGING',
}
# Code de refus par defaut envoye a Skybox, selon l'etape atteinte.
REFUSE_CODE = {
    'picking': 'PICKING_IN_PROGRESS',
    'picked': 'ALREADY_PICKED',
    'packed': 'ALREADY_PACKED',
    'ready': 'ALREADY_PACKED',
}

# Dernier jeton servi dans le tourniquet des pickers.
PICKER_CURSOR = 'skybox.picker_cursor'
# Un picker sans activite depuis ce delai sort du cycle.
PICKER_IDLE_MINUTES = 5
# Delai avant redistribution des ordres d'un picker sorti du cycle.
REASSIGN_DELAY_PARAM = 'skybox.picker_reassign_delay'
DEFAULT_REASSIGN_DELAY = 60
# Ordres encore "a faire", redistribues quand leur picker sort du cycle.
REASSIGN_STATES = ('new', 'picking', 'picked', 'packed', 'ready')
# Ordres qu'on peut deplacer pour equilibrer la charge (colis pas encore
# tous preleves). Les Nouveau partent en premier, puis les Picking.
BALANCE_STATES = ('new', 'picking')

# --- Batches de preparation (regroupement de colis preleves ensemble) ---
# Nombre de colis par batch cree automatiquement (0 = creation manuelle seule).
BATCH_SIZE_PARAM = 'skybox.batch_size'
DEFAULT_BATCH_SIZE = 10
# Statut du batch deduit de l'etape de picking de l'ordre.
BATCH_STATE_FROM_STATE = {
    'new': 'not_ready',
    'picking': 'in_progress',
    'picked': 'done',
    'packed': 'done',
    'ready': 'done',
    'dispatched': 'done',
}


class SkyboxPreparationOrder(models.Model):
    """Ordre de preparation envoye par Skybox (PREPARATION_ORDER)."""
    _name = 'skybox.preparation.order'
    _description = "Shiplik preparation order"
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'

    name = fields.Char(
        string="Shiplik order", required=True, index=True, readonly=True,
        copy=False)
    reference = fields.Char(
        string="Odoo reference", readonly=True, copy=False, index=True,
        help="partnerOrderRef returned to Shiplik.")
    order_type = fields.Char(string="Type", readonly=True)
    priority = fields.Char(string="Priority", readonly=True)
    state = fields.Selection(
        selection=[(key, label) for key, label, _code in STEPS]
        + [('cancelled', "Cancelled")],
        string="Status", default='new', required=True, tracking=True,
        group_expand='_expand_states',
    )
    warehouse_code = fields.Char(string="Warehouse code", readonly=True)
    warehouse_id = fields.Many2one(
        comodel_name='stock.warehouse', string="Warehouse")

    skybill_number = fields.Char(string="Skybill", readonly=True)
    skybill_status = fields.Char(string="Skybill status", readonly=True, tracking=True)
    paid_at = fields.Datetime(string="Paid on", readonly=True)

    suite_number = fields.Char(string="Customer suite", readonly=True)
    partner_id = fields.Many2one(comodel_name='res.partner', string="Customer")
    # Consolidation : la commande Skybox (parent, "commande groupee") est
    # decoupee en un ordre par colis (enfants) ; seul le parent dialogue
    # avec Skybox.
    is_group = fields.Boolean(
        string="Grouped order", readonly=True, index=True,
        help="Shiplik consolidation order, split into one order per parcel.")
    parent_id = fields.Many2one(
        comodel_name='skybox.preparation.order', string="Parent grouped order",
        readonly=True, index=True, ondelete='cascade')
    child_ids = fields.One2many(
        comodel_name='skybox.preparation.order', inverse_name='parent_id',
        string="Grouped orders")
    child_count = fields.Integer(compute='_compute_child_count', string="Orders")
    parent_skybill_number = fields.Char(
        related='parent_id.skybill_number', string="Skybill parent")
    # --- Batch (vague de picking : plusieurs colis preleves ensemble) ---
    is_batch = fields.Boolean(
        string="Batch", readonly=True, index=True, copy=False,
        help="Picking wave: an order grouping parcels from several Shiplik orders, prepared together by one picker.")
    batch_state = fields.Selection(
        selection=[
            ('not_ready', "Not ready"),
            ('in_progress', "In progress"),
            ('done', "Done"),
        ],
        string="Batch status", compute='_compute_batch_state', store=True,
        help="Batch progress: Not ready (waiting for the picker), In progress (picking started), Done (all parcels picked).")
    batch_id = fields.Many2one(
        comodel_name='skybox.preparation.order', string="Parent batch",
        index=True, ondelete='set null', copy=False,
        help="Picking wave (batch) grouping this Shiplik order.")
    batch_group = fields.Char(
        string="Batch grouping", compute='_compute_batch_group',
        store=True, index=True,
        help="Board grouping key: the batch name if the order belongs to one (or is a batch itself), otherwise \"No batch\".")
    product_summary = fields.Text(
        string="Products", compute='_compute_product_summary',
        help="Items contained in each parcel of this order/batch.")

    agent_id = fields.Many2one(
        comodel_name='res.users', string="Picker", tracking=True, index=True,
        help="Picker connected to the mobile app, assigned in turn.")

    ship_to_name = fields.Char(string="Recipient")
    ship_to_phone = fields.Char(string="Phone")
    ship_to_address = fields.Char(string="Address")
    ship_to_city = fields.Char(string="City")
    ship_to_country_id = fields.Many2one(
        comodel_name='res.country', string="Country")

    total_parcels = fields.Integer(string="Number of parcels", readonly=True)
    total_weight = fields.Float(string="Total weight (kg)", readonly=True, digits=(12, 3))
    instructions = fields.Text(string="Instructions", readonly=True)
    requested_by = fields.Char(string="Requested by", readonly=True)
    requested_at = fields.Datetime(string="Requested on", readonly=True)

    cancel_reason = fields.Text(string="Cancellation reason", readonly=True, tracking=True)
    cancelled_at = fields.Datetime(string="Cancelled on", readonly=True)

    # --- Demande d'annulation Skybox (PREPARATION_ORDER_CANCELLED) ---
    cancel_state = fields.Selection(
        selection=[
            ('requested', "Cancellation requested"),
            ('refused', "Cancellation refused"),
        ],
        string="Cancellation request", readonly=True, tracking=True, index=True,
        help="Cancellation requested: steps are blocked until the warehouse decides (Confirm cancellation / Refuse).")
    cancel_requested_by = fields.Char(string="Cancellation requested by", readonly=True)
    cancel_requested_at = fields.Datetime(string="Cancellation requested on", readonly=True)
    cancel_reached_step = fields.Char(
        string="Step known by Shiplik", readonly=True,
        help="Last step reported to Shiplik at the time of the request.")
    cancel_decision = fields.Selection(
        selection=[('CANCELLED', "Cancellation confirmed"), ('REFUSED', "Cancellation refused")],
        string="Decision to send", readonly=True,
        help="Decision not accepted by Shiplik yet: automatic retry.")
    cancel_refuse_message = fields.Char(
        string="Refusal reason",
        help="Explanation sent to Shiplik if the cancellation is refused.")
    cancel_sync_message = fields.Char(string="Shiplik response (cancellation)", readonly=True)
    cancel_blocked = fields.Boolean(
        string="Cancellation pending", compute='_compute_cancel_blocked',
        help="This order or its grouped order is waiting for a cancellation decision.")
    last_event_id = fields.Char(string="Last eventId", readonly=True)

    # --- Carton final (PACKED) ---
    package_code = fields.Char(string="Carton code")

    # --- Expedition (DISPATCHED) ---
    carrier = fields.Char(string="Carrier", tracking=True)
    carrier_tracking_number = fields.Char(
        string="Carrier tracking no.", tracking=True)

    # --- Exception (EXCEPTION) ---
    has_exception = fields.Boolean(string="Exception in progress", readonly=True)
    exception_code = fields.Char(string="Exception code")
    exception_message = fields.Char(string="Exception message")

    # --- Synchronisation avec Skybox (appel d'avancement) ---
    sync_state = fields.Selection(
        selection=[
            ('none', "Nothing to send"),
            ('pending', "To send"),
            ('sent', "Sent"),
            ('error', "Error"),
        ],
        string="Shiplik sending", default='none', readonly=True, tracking=True,
    )
    pending_status = fields.Char(string="Step to send", readonly=True)
    last_sent_status = fields.Char(string="Last step sent", readonly=True)
    sync_message = fields.Char(string="Shiplik response", readonly=True)
    sync_date = fields.Datetime(string="Last sending", readonly=True)

    line_ids = fields.One2many(
        comodel_name='skybox.preparation.order.line', inverse_name='order_id',
        string="Parcels to prepare",
    )
    event_ids = fields.One2many(
        comodel_name='skybox.event', inverse_name='preparation_order_id',
        string="Events",
    )

    _sql_constraints = [
        ('name_uniq', 'unique(name)', "This preparation order already exists."),
    ]

    # --- Affichage kanban ---
    picked_count = fields.Integer(string="Picked parcels", compute='_compute_kanban_info')
    pick_progress = fields.Integer(string="Picking progress (%)", compute='_compute_kanban_info')
    has_fragile = fields.Boolean(string="Contains fragile items", compute='_compute_kanban_info')
    location_summary = fields.Char(string="Locations", compute='_compute_kanban_info')

    @api.depends('line_ids.pick_state', 'line_ids.fragile',
                 'line_ids.bag_id', 'line_ids.current_bag_code')
    def _compute_kanban_info(self):
        for order in self:
            lines = order.line_ids
            total = len(lines) or order.total_parcels
            picked = len(lines.filtered('pick_state'))
            order.picked_count = picked
            order.pick_progress = int(picked * 100 / total) if total else 0
            order.has_fragile = any(lines.mapped('fragile'))
            # Bin Odoo du colis s'il est range, sinon son bag (jamais la
            # position envoyee par Skybox, qui peut ne pas exister dans Odoo).
            places = []
            for line in lines:
                # Meme regle que la colonne "Emplacement actuel" : colis
                # preleve -> son bag ; sinon bin Odoo, sinon bag.
                bag = (line.wh_bag_id.name or line.current_bag_code
                       or line.bag_id.name)
                pick_bag = line.bag_id.name or line.current_bag_code
                if line.pick_state == 'PICKED' and pick_bag:
                    place = line.current_bag_code or line.bag_id.name
                else:
                    place = line.wh_location_id.name or bag
                if place and place not in places:
                    places.append(place)
            order.location_summary = (", ".join(places) if len(places) <= 2
                                      else "%s emplacements" % len(places)) or False

    @api.depends('child_ids')
    def _compute_child_count(self):
        for order in self:
            order.child_count = len(order.child_ids)

    @api.depends('is_batch', 'state')
    def _compute_batch_state(self):
        for order in self:
            order.batch_state = (
                BATCH_STATE_FROM_STATE.get(order.state, 'not_ready')
                if order.is_batch and order.state != 'cancelled' else False)

    @api.depends('is_batch', 'name', 'batch_id', 'batch_id.name')
    def _compute_batch_group(self):
        """Cle de regroupement du tableau : un batch (et les ordres qu'il
        regroupe) partagent le nom du batch ; les ordres hors batch tombent
        dans "Sans batch"."""
        for order in self:
            if order.is_batch:
                order.batch_group = order.name
            elif order.batch_id:
                order.batch_group = order.batch_id.name
            else:
                order.batch_group = "Sans batch"

    @api.depends('line_ids.tracking_number',
                 'line_ids.parcel_id.line_ids.description',
                 'line_ids.parcel_id.line_ids.quantity')
    def _compute_product_summary(self):
        """Resume des articles, colis par colis :
        "SP-CINT-P: Article004 x1"."""
        for order in self:
            chunks = []
            for line in order.line_ids:
                parcel = line.parcel_id
                items = []
                if parcel:
                    for item in parcel.line_ids:
                        desc = (item.description or '/').strip()
                        qty = item.quantity or 0.0
                        items.append("%s x%g" % (desc, qty) if qty else desc)
                label = line.tracking_number or (
                    parcel.display_name if parcel else '')
                if items:
                    chunks.append("%s: %s" % (label, ", ".join(items)))
                elif label:
                    chunks.append(label)
            order.product_summary = "\n".join(chunks)

    def init(self):
        """Backfill `batch_id` pour les ordres deja regroupes dans un batch
        actif (les batches crees avant l'ajout du champ)."""
        self.env.cr.execute("""
            UPDATE skybox_preparation_order o
            SET batch_id = bl.order_id
            FROM skybox_preparation_order_line bl
            JOIN skybox_preparation_order b ON b.id = bl.order_id
            WHERE bl.source_order_id = o.id
              AND b.is_batch = TRUE AND b.state != 'cancelled'
              AND o.batch_id IS DISTINCT FROM bl.order_id
        """)
        if self.env.cr.rowcount:
            self.env.invalidate_all()
            self.search([])._compute_batch_group()

    def action_open_group(self):
        """Ouvre la commande groupee (parent) ou ses ordres (enfants)."""
        self.ensure_one()
        if self.parent_id:
            return {'type': 'ir.actions.act_window', 'res_model': self._name,
                    'res_id': self.parent_id.id, 'view_mode': 'form'}
        return {'type': 'ir.actions.act_window', 'res_model': self._name,
                'name': "Ordres de %s" % self.name, 'view_mode': 'list,form',
                'domain': [('parent_id', '=', self.id)]}

    @api.model
    def _expand_states(self, states, domain):
        # Les ordres expedies sont dans "Past orders", pas dans le kanban.
        # Filtre "Masquer les annules" actif : pas de colonne Annule.
        hidden = {'dispatched'}
        if ('state', '!=', 'cancelled') in [tuple(d) for d in domain
                                            if isinstance(d, (list, tuple))]:
            hidden.add('cancelled')
        return [key for key, _ in self._fields['state'].selection
                if key not in hidden]

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('reference'):
                vals['reference'] = self.env['ir.sequence'].next_by_code(
                    'skybox.preparation.order') or vals.get('name')
            # Seuls les batches sont affectes a un picker : les ordres Skybox
            # attendent d'etre regroupes dans un batch (vague de picking).
            if (vals.get('is_batch') and not vals.get('agent_id')
                    and vals.get('state', 'new') != 'cancelled'):
                vals['agent_id'] = self._next_picker().id
        return super().create(vals_list)

    @api.model
    def _cycle_member(self, user):
        """Utilisateur qui recoit des batches a tour de role quand il est
        connecte a l'app : case Picker cochee (Admin implique Picker), quels
        que soient ses autres roles."""
        picker = self.env.ref('skybox_custom.group_skybox_picker', raise_if_not_found=False)
        return bool(picker and picker in user.sudo().groups_id)

    @api.model
    def _picker_cycle(self):
        """Jetons du cycle des pickers, 1 par utilisateur, dans l'ordre de
        connexion.

        Un picker deconnecte (jeton revoque/expire) ou inactif depuis
        PICKER_IDLE_MINUTES sort du cycle ; un nouveau connecte entre a la fin.
        Comptent : les utilisateurs avec la case Picker cochee."""
        picker = self.env.ref('skybox_custom.group_skybox_picker', raise_if_not_found=False)
        if not picker:
            return []
        now = fields.Datetime.now()
        tokens = self.env['skybox.access.token'].sudo().search([
            ('active', '=', True),
            ('expiry', '>', now),
            ('last_used', '>', now - timedelta(minutes=PICKER_IDLE_MINUTES)),
            ('user_id.active', '=', True),
            ('user_id.groups_id', 'in', picker.id),
        ], order='id')
        cycle, seen = [], set()
        for token in tokens:
            user = token.user_id
            if user.id in seen or not self._cycle_member(user):
                continue
            seen.add(user.id)
            cycle.append(token)
        return cycle

    @api.model
    def _next_picker(self, cycle=None):
        """Tourniquet : premier jeton apres le dernier servi, puis retour au
        debut. Retourne le picker (res.users), vide si personne n'est connecte."""
        if cycle is None:
            cycle = self._picker_cycle()
        if not cycle:
            return self.env['res.users']
        params = self.env['ir.config_parameter'].sudo()
        cursor = int(params.get_param(PICKER_CURSOR, 0) or 0)
        token = next((t for t in cycle if t.id > cursor), cycle[0])
        params.set_param(PICKER_CURSOR, token.id)
        return token.user_id

    @api.model
    def _open_orders_domain(self):
        # Seuls les batches sont affectes aux pickers (pas encore termines).
        return [('is_batch', '=', True), ('state', 'in', BALANCE_STATES)]

    @api.model
    def _picker_orders_domain(self, user):
        """Ordres envoyes a l'app du picker. Un batch est fini pour lui des
        Picked (l'emballage se fait dans le backoffice) : il n'est plus
        renvoye, contrairement aux ordres hors batch."""
        return [('agent_id', '=', user.id), ('state', 'in', REASSIGN_STATES),
                '|', ('is_batch', '=', False), ('state', 'in', BALANCE_STATES)]

    @api.model
    def _reassign_delay(self):
        """Delai (minutes) avant de redistribuer les ordres d'un picker sorti
        du cycle (Parametres > Skybox). 0 = immediatement."""
        value = self.env['ir.config_parameter'].sudo().get_param(
            REASSIGN_DELAY_PARAM, DEFAULT_REASSIGN_DELAY)
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            return DEFAULT_REASSIGN_DELAY

    @api.model
    def _picker_reassign_at(self, users):
        """Date a partir de laquelle les ordres de chaque picker sorti du
        cycle seront redistribues : {user_id: datetime}. Le delai compte a
        partir du moment ou il a quitte le cycle (deconnexion / inactivite)."""
        delay = timedelta(minutes=self._reassign_delay())
        return {user.id: user.skybox_left_cycle_at + delay
                for user in users.sudo() if user.skybox_left_cycle_at}

    @api.model
    def _rebalance_pickers(self):
        """Redistribue a tour de role :
        - les ordres sans picker (tout de suite),
        - les ordres des pickers sortis du cycle depuis plus que le delai
          configure (Parametres > Skybox).
        Ne fait rien si aucun picker n'est connecte (les ordres restent)."""
        cycle = self._picker_cycle()
        if not cycle:
            return
        connected = [t.user_id.id for t in cycle]
        # Revenus dans le cycle (activite reprise sans nouvelle connexion) :
        # le delai en cours est annule.
        back = self.env['res.users'].sudo().browse(connected).filtered('skybox_left_cycle_at')
        if back:
            back.write({'skybox_left_cycle_at': False})
        orders = self.sudo().search(self._open_orders_domain() + [
            '|', ('agent_id', '=', False), ('agent_id', 'not in', connected),
        ], order='id')
        now = fields.Datetime.now()
        # Picker absent sans date de sortie (inactif, ou ordres affectes a la
        # main) : le delai demarre maintenant.
        absent = orders.agent_id.sudo().filtered(lambda u: not u.skybox_left_cycle_at)
        if absent:
            absent.write({'skybox_left_cycle_at': now})
        reassign_at = self._picker_reassign_at(orders.agent_id)
        moved = {}
        for order in orders:
            old = order.agent_id
            if old and reassign_at.get(old.id, now) > now:
                continue  # Delai pas encore ecoule : il peut encore revenir.
            new = self._next_picker(cycle)
            order.agent_id = new
            if old:
                moved.setdefault(old, []).append((order, new))
        Log = self.env['skybox.picker.log'].sudo()
        for old, items in moved.items():
            Log._log(old, 'reassigned', self.browse([o.id for o, _n in items]),
                     note=self._moved_note(items))
        self._even_out_pickers(cycle)

    @api.model
    def _even_out_pickers(self, cycle):
        """Equilibre la charge entre les pickers connectes : tant qu'un picker
        a au moins 2 ordres ouverts de plus qu'un autre, on lui retire un
        ordre Nouveau (sinon Picking), le plus recent, pour le donner au
        moins charge. Les ordres Picked / Packed / Pret ne bougent pas.
        Ex. : 5 ordres en attente, A se connecte -> A a 5 ; B se connecte ->
        A 3, B 2 ; C se connecte -> A 2, B 2, C 1."""
        if len(cycle) < 2:
            return
        users = [t.user_id for t in cycle]
        orders = self.sudo().search(self._open_orders_domain() + [
            ('agent_id', 'in', [u.id for u in users])], order='id')
        load = {u.id: orders.filtered(lambda o, u=u: o.agent_id == u) for u in users}
        moved = {}
        while True:
            # Ordre du cycle en cas d'egalite : le premier connecte recoit.
            low = min(users, key=lambda u: len(load[u.id]))
            high = max(users, key=lambda u: len(load[u.id]))
            if len(load[high.id]) - len(load[low.id]) < 2:
                break
            movable = (load[high.id].filtered(lambda o: o.state == 'new')
                       or load[high.id].filtered(lambda o: o.state in BALANCE_STATES))
            if not movable:
                # Ce picker n'a que des ordres avances : on ne les touche pas.
                users.remove(high)
                if len(users) < 2:
                    break
                continue
            order = movable[-1]
            order.agent_id = low
            load[high.id] -= order
            load[low.id] |= order
            moved.setdefault(high, []).append((order, low))
        Log = self.env['skybox.picker.log'].sudo()
        for old, items in moved.items():
            Log._log(old, 'balanced', self.browse([o.id for o, _n in items]),
                     note="Reequilibrage : " + ", ".join(
                         "%s -> %s" % (o.name, n.name) for o, n in items))

    @api.model
    def _moved_note(self, items):
        return "Redistribues : " + ", ".join(
            "%s -> %s" % (order.name, new.name) for order, new in items)

    @api.model
    def _picker_logout(self, user):
        """Deconnexion d'un picker : journal ; ses ordres sont redistribues
        apres le delai configure s'il ne revient pas."""
        Log = self.env['skybox.picker.log'].sudo()
        orders = self.sudo().search(
            self._open_orders_domain() + [('agent_id', '=', user.id)], order='id')
        if user.id in [t.user_id.id for t in self._picker_cycle()]:
            # Encore connecte sur un autre appareil : il garde ses ordres.
            Log._log(user, 'logout', orders,
                     note="Encore connecte sur un autre appareil, ordres conserves.")
            return
        user.sudo().skybox_left_cycle_at = fields.Datetime.now()
        if not orders:
            Log._log(user, 'logout', orders)
            return
        delay = self._reassign_delay()
        if delay:
            when = fields.Datetime.context_timestamp(
                self, fields.Datetime.now() + timedelta(minutes=delay))
            note = ("Deconnecte avec %s ordre(s) actif(s) : redistribues aux "
                    "autres pickers a partir de %s (delai %s min) s'il ne se "
                    "reconnecte pas." % (len(orders), when.strftime('%d/%m/%Y %H:%M'), delay))
        else:
            note = "Deconnecte avec %s ordre(s) actif(s) : redistribution immediate." % len(orders)
        Log._log(user, 'logout', orders, note=note)
        if not delay:
            self._rebalance_pickers()

    @api.model
    def _picker_login(self, user):
        """Connexion d'un picker : journal + reprise des ordres en attente."""
        # De retour dans le cycle : il garde ses ordres, le delai est annule.
        user.sudo().skybox_left_cycle_at = False
        self.env['skybox.picker.log'].sudo()._log(user, 'login')
        self._rebalance_pickers()

    @api.model
    def _cron_rebalance_pickers(self):
        self._rebalance_pickers()

    def write(self, vals):
        res = super().write(vals)
        if vals.get('state') == 'dispatched':
            self._mark_past()
        if vals.get('state') == 'cancelled':
            # Commande groupee annulee par Skybox : ses ordres aussi.
            kids = self.filtered('is_group').child_ids.filtered(
                lambda c: c.state not in ('dispatched', 'cancelled'))
            if kids:
                kids.write({'state': 'cancelled',
                            'cancel_reason': vals.get('cancel_reason') or False,
                            'cancelled_at': vals.get('cancelled_at') or fields.Datetime.now()})
        return res

    # ------------------------------------------------------------------
    # Past orders : ordres expedies + leurs colis retires des autres menus
    # ------------------------------------------------------------------
    def _tracking_numbers(self):
        return set(filter(None, self.line_ids.mapped('tracking_number')
                          + self.line_ids.parcel_id.mapped('tracking_number')))

    def _related_parcels(self):
        tns = list(self._tracking_numbers())
        return self.line_ids.parcel_id | self.env['skybox.parcel'].sudo().search(
            [('tracking_number', 'in', tns)])

    def _related_pickings(self, parcels):
        tns = list(self._tracking_numbers())
        return parcels.picking_id | self.env['stock.picking'].sudo().search([
            ('picking_type_code', '=', 'incoming'),
            ('tracking_number', 'in', tns),
        ])

    def _related_prealertes(self, parcels):
        tns = list(self._tracking_numbers())
        return parcels.prealerte_id | self.env['skybox.prealerte'].sudo().search(
            [('tracking_number', 'in', tns)])

    def _mark_past(self):
        """Retire les colis de l'ordre expedie de tous les autres menus."""
        if not self:
            return
        parcels = self._related_parcels()
        parcels.write({'skybox_past': True})
        self._related_pickings(parcels).write({'skybox_past': True})
        self._related_prealertes(parcels).write({'skybox_past': True})

    @api.model
    def _init_past(self):
        """Mise a jour du module : ordres deja expedies -> Past orders."""
        self.sudo().search([('state', '=', 'dispatched')])._mark_past()

    def action_history(self):
        """Bouton Historique sur un ordre : pop-up du colis s'il n'y en a
        qu'un, sinon la liste de ses colis (chacun avec son Historique)."""
        self.ensure_one()
        tns = sorted(self._tracking_numbers())
        if len(tns) <= 1:
            return self._history_popup(tns[0] if tns else False)
        action = self.env['ir.actions.act_window']._for_xml_id(
            'skybox_custom.action_skybox_past_order')
        action['domain'] = [('order_id', '=', self.id)]
        action['name'] = "Colis de %s" % self.name
        return action

    def action_order_history(self):
        """Bouton Historique de la fiche ordre : tout l'ordre (tous ses
        colis, ses ordres groupes et les messages Skybox) dans une pop-up."""
        return self._history_popup(False)

    def _history_popup(self, tracking_number):
        """Pop-up : historique d'UN colis de l'ordre (ou de tout l'ordre si
        `tracking_number` est vide)."""
        self.ensure_one()
        wizard = self.env['skybox.colis.history'].create({
            'order_id': self.id,
            'tracking_number': tracking_number,
        })
        return {
            'type': 'ir.actions.act_window',
            'name': ("Historique du colis %s" % tracking_number if tracking_number
                     else "Historique de l'ordre %s" % self.name),
            'res_model': 'skybox.colis.history',
            'res_id': wizard.id,
            'view_mode': 'form',
            'target': 'new',
        }

    def _history_rows(self, tracking_number=None):
        """Lignes de l'historique, triees par date. Avec `tracking_number` :
        uniquement ce colis + les etapes de l'ordre (communes a ses colis)."""
        rows = []
        parcels = self._related_parcels()

        def add(date, tn, step, detail='', user='', kind='order'):
            if date:
                rows.append({'date': date, 'tracking_number': tn or False,
                             'step': step, 'detail': detail or '',
                             'user': user or '', 'kind': kind})

        # Prealertes
        for pre in self._related_prealertes(parcels):
            add(pre.create_date, pre.tracking_number, "Prealerte",
                "Prealerte %s creee" % pre.name, pre.create_uid.name, 'prealerte')
        # Reception / stockage / transferts (historique des receptions)
        pickings = self._related_pickings(parcels)
        actions = dict(self.env['skybox.picking.history']._fields['action']._description_selection(self.env))
        for h in self.env['skybox.picking.history'].sudo().search(
                [('picking_id', 'in', pickings.ids)]):
            # Lignes automatiques des evenements Skybox (deja "Colis traite").
            if (h.note or '').startswith(('Skybox ', 'Shiplik ')):
                continue
            detail = " / ".join(filter(None, [
                h.picking_id.name,
                h.location_id.complete_name and "Emplacement : %s" % h.location_id.complete_name,
                h.bag_id.name and "Bag : %s" % h.bag_id.name,
                h.note]))
            add(h.date, h.picking_id.tracking_number,
                "Reception - %s" % actions.get(h.action, h.action), detail, h.user_id.name,
                'reception')
        # Traitement Skybox du colis
        for parcel in parcels:
            add(parcel.processed_at, parcel.tracking_number, "Colis traite",
                " / ".join(filter(None, [parcel.package_condition, parcel.result])),
                parcel.processed_by, 'parcel')
            add(parcel.skybill_date, parcel.tracking_number, "Skybill",
                "Skybill %s" % (parcel.skybill_number or ''), '', 'parcel')
            add(parcel.decided_at, parcel.tracking_number, "Decision",
                " / ".join(filter(None, [parcel.decision_kind, parcel.decision_note])),
                parcel.decided_by, 'parcel')
        # Ordres precedents des memes colis (ex. ordre annule puis relance par
        # Skybox sous un nouveau numero), puis l'ordre lui-meme.
        top = self.parent_id or self
        Line = self.env['skybox.preparation.order.line'].sudo()
        tns = [tn for tn in self._tracking_numbers() if tn]
        previous = self.browse()
        if tns:
            domain = ['|'] * (len(tns) - 1) + [
                ('tracking_number', '=ilike', tn) for tn in tns]
            if not self.is_group:
                # Ordre d'un seul colis : l'ancien ordre de CE colis, pas
                # toute l'ancienne commande groupee.
                domain = [('order_id.is_group', '=', False)] + domain
            for line in Line.search(domain):
                prev = (line.order_id if not self.is_group
                        else line.order_id.parent_id or line.order_id)
                if prev.id < top.id:
                    previous |= prev
        for prev in previous.sorted('id'):
            self._history_order_rows(add, prev, previous=True)
            nxt = (previous.sorted('id').filtered(lambda o, p=prev: o.id > p.id)[:1] or self)
            if prev.state == 'cancelled':
                add(prev.cancelled_at, False, "Ordre annule",
                    "Ordre %s annule%s - relance par Shiplik : %s" % (
                        prev.name,
                        " (motif : %s)" % prev.cancel_reason if prev.cancel_reason else "",
                        nxt.name),
                    '', 'event')
        last = previous.sorted('id')[-1:]
        self._history_order_rows(
            add, self, relaunch_of=last if last.state == 'cancelled' else None)
        if self.state == 'dispatched' and self.carrier_tracking_number:
            add(self.write_date, False, "Expedie",
                "%s - suivi %s" % (self.carrier or '', self.carrier_tracking_number),
                '', 'done')
        if tracking_number:
            rows = [r for r in rows if r['tracking_number'] in (False, tracking_number)]
        return sorted(rows, key=lambda r: r['date'])

    def _history_order_rows(self, add, order, previous=False, relaunch_of=None):
        """Lignes de l'historique pour un ordre : reception, changements de
        statut / picker / annulation (aussi ceux de sa commande groupee et de
        ses ordres groupes) et messages Skybox."""
        received = "Ordre %s recu (%s colis)" % (order.name, order.total_parcels)
        if relaunch_of:
            received += " - relance de %s" % relaunch_of.name
        add(order.requested_at or order.create_date, False,
            "Ordre precedent" if previous else "Ordre de preparation",
            received, order.requested_by)
        family = order | order.parent_id | order.child_ids
        if order.is_group and self.env.context.get('skybox_history_own'):
            # Bloc "commande groupee" : ses ordres ont chacun leur bloc.
            family = order
        names = {o.id: o.name for o in family}
        messages = self.env['mail.message'].sudo().search([
            ('model', '=', self._name), ('res_id', 'in', family.ids)], order='date, id')
        for msg in messages:
            prefix = ("%s : " % names.get(msg.res_id, '')
                      if previous or msg.res_id != order.id else "")
            from_group = order.parent_id and msg.res_id == order.parent_id.id
            for tv in msg.sudo().tracking_value_ids:
                if previous and order.state == 'cancelled' and (
                        tv.field_id.name == 'cancel_state'
                        or (tv.field_id.name == 'state' and tv.new_value_char in CANCELLED_LABELS)):
                    # Ancien ordre annule : une seule ligne "Ordre annule".
                    continue
                if from_group and not (
                        tv.field_id.name == 'cancel_state'
                        or (tv.field_id.name == 'state'
                            and tv.new_value_char in SHIPPED_LABELS + CANCELLED_LABELS)):
                    # Commande groupee : ses autres etapes viennent des autres
                    # ordres du regroupement, pas de celui-ci.
                    continue
                if tv.field_id.name == 'state':
                    add(msg.date, False, "Statut : %s" % (tv.new_value_char or ''),
                        "%s%s -> %s" % (prefix, tv.old_value_char or '', tv.new_value_char or ''),
                        msg.author_id.name)
                elif tv.field_id.name == 'agent_id':
                    add(msg.date, False, "Picker",
                        "%s%s -> %s" % (prefix, tv.old_value_char or '-', tv.new_value_char or '-'),
                        msg.author_id.name)
                elif tv.field_id.name == 'cancel_state':
                    add(msg.date, False, "Annulation : %s" % (tv.new_value_char or 'terminee'),
                        "%s%s" % (prefix, order.cancel_reason or ''), msg.author_id.name)
        # Messages Skybox (annulation, ...) ; la reception de l'ordre est
        # deja la ligne ci-dessus.
        for event in family.event_ids.filtered(lambda e: e.event_type != 'PREPARATION_ORDER'):
            add(event.occurred_at or event.received_at, False,
                "Shiplik : %s" % event.event_type,
                " / ".join(filter(None, [event.ack_status, event.message])),
                '', 'event')

    @api.model
    def _init_references(self):
        for order in self.search([('reference', '=', False)], order='id'):
            order.reference = self.env['ir.sequence'].next_by_code(
                'skybox.preparation.order') or order.name

    # ------------------------------------------------------------------
    # Evenements Skybox -> Odoo
    # ------------------------------------------------------------------
    @api.model
    def _apply_event(self, data, event):
        Parcel = self.env['skybox.parcel']
        Package = self.env['stock.quant.package']
        Location = self.env['stock.location']
        ship_to = data.get('shipTo') or {}
        totals = data.get('totals') or {}

        partner = self.env['skybox.prealerte']._find_or_create_partner(
            data.get('customer') or {})
        country = self.env['res.country']
        if ship_to.get('countryCode'):
            country = country.search(
                [('code', '=ilike', ship_to['countryCode'])], limit=1)

        lines = []
        for item in data.get('parcels') or []:
            if not isinstance(item, dict):
                continue
            loc = item.get('currentLocation') or {}
            dims = item.get('dimensionsCm') or {}
            tracking = item.get('trackingNumber') or False
            location = Location.browse()
            if loc.get('locationCode'):
                location = Location.search([
                    ('usage', '=', 'internal'),
                    '|', ('barcode', '=ilike', loc['locationCode']),
                    ('name', '=ilike', loc['locationCode']),
                ], limit=1)
            lines.append((0, 0, {
                'tracking_number': tracking,
                'parcel_id': Parcel.search(
                    [('tracking_number', '=ilike', tracking)], limit=1).id
                if tracking else False,
                'skybill_number': item.get('skybillNumber') or False,
                'current_bag_code': item.get('currentBagCode') or False,
                'bag_id': Package._skybox_find(
                    item.get('currentBagCode')).id,
                'zone_code': loc.get('zoneCode') or False,
                'aisle_code': loc.get('aisleCode') or False,
                'rack_code': loc.get('rackCode') or False,
                'location_code': loc.get('locationCode') or False,
                'location_id': location.id,
                'weight': to_float(item.get('weightKg')),
                'length_cm': to_float(dims.get('length')),
                'width_cm': to_float(dims.get('width')),
                'height_cm': to_float(dims.get('height')),
                'fragile': bool(item.get('fragile')),
            }))

        vals = {
            'name': data['orderId'],
            'order_type': data.get('orderType') or False,
            'priority': data.get('priority') or False,
            'warehouse_code': data.get('warehouseCode') or False,
            'warehouse_id': Parcel._warehouse(data.get('warehouseCode')).id,
            'skybill_number': data.get('skybillNumber') or False,
            'skybill_status': data.get('skybillStatus') or False,
            'paid_at': parse_skybox_datetime(data.get('paidAt')),
            'suite_number': data.get('suiteNumber') or False,
            'partner_id': partner.id if partner else False,
            'ship_to_name': ship_to.get('name') or False,
            'ship_to_phone': ship_to.get('phone') or False,
            # Skybox (contrat v2) : addressLine1 (+ addressLine, meme valeur),
            # stateRegion pour la region.
            'ship_to_address': (ship_to.get('addressLine1') or ship_to.get('addressLine')
                                or False),
            'ship_to_city': ship_to.get('city') or False,
            'ship_to_country_id': country.id,
            # Complements pour le transporteur Express (si Skybox les envoie).
            'ship_to_email': ship_to.get('email') or False,
            'ship_to_address2': ship_to.get('addressLine2') or False,
            'ship_to_state': (ship_to.get('stateRegion') or ship_to.get('state')
                              or ship_to.get('region') or ship_to.get('province')
                              or False),
            'ship_to_zip': str(ship_to.get('postalCode') or ship_to.get('postCode')
                               or ship_to.get('zipCode') or ship_to.get('zip') or '') or False,
            'total_parcels': to_int(totals.get('parcelCount')),
            'total_weight': to_float(totals.get('weightKg')),
            'instructions': data.get('instructions') or False,
            'requested_by': data.get('requestedBy') or False,
            'requested_at': parse_skybox_datetime(data.get('requestedAt')),
            'last_event_id': event.event_id,
            'line_ids': lines,
        }
        # Un seul ordre par commande Skybox, quel que soit le nombre de colis
        # (plus de decoupage en un ordre par colis). Les colis sont ensuite
        # regroupes dans des batches (vagues de picking) cote entrepot.
        return self.create(vals)

    LINE_COPY_FIELDS = (
        'tracking_number', 'parcel_id', 'skybill_number', 'current_bag_code',
        'bag_id', 'zone_code', 'aisle_code', 'rack_code', 'location_code',
        'location_id', 'weight', 'length_cm', 'width_cm', 'height_cm', 'fragile')

    @api.model
    def _init_cancel_refused(self):
        """Mise a jour du module : ordres dont un envoi a ete refuse
        definitivement par Skybox -> Annule."""
        for order in self.search([('sync_state', '=', 'error'),
                                  ('state', 'not in', ('cancelled', 'dispatched'))]):
            order.write({
                'state': 'cancelled',
                'cancelled_at': fields.Datetime.now(),
                'cancel_reason': "Envoi refuse par Shiplik : %s" % (order.sync_message or ''),
            })

    @api.model
    def _init_split_consolidations(self):
        """Mise a jour du module : ordres de consolidation (2 colis ou plus)
        pas encore commences -> commande groupee + un ordre par colis."""
        orders = self.search([
            ('order_type', '=ilike', 'CONSOLIDATION'), ('state', '=', 'new'),
            ('is_group', '=', False), ('parent_id', '=', False),
        ])
        for group in orders.filtered(lambda o: len(o.line_ids) > 1):
            group.write({'is_group': True, 'agent_id': False})
            for index, line in enumerate(group.line_ids, start=1):
                line_vals = {f: line[f].id if hasattr(line[f], 'id') and line._fields[f].type == 'many2one'
                             else line[f] for f in self.LINE_COPY_FIELDS}
                group.copy({
                    'name': "%s/%s" % (group.name, index),
                    'reference': False,
                    'is_group': False,
                    'parent_id': group.id,
                    'agent_id': False,
                    'skybill_number': line.skybill_number or group.skybill_number,
                    'total_parcels': 1,
                    'total_weight': line.weight,
                    'line_ids': [(0, 0, line_vals)],
                })

    @api.model
    def _receive_cancel(self, data, event):
        """PREPARATION_ORDER_CANCELLED. Retourne (ordre, statut ACK, note) ou
        leve SkyboxEventRejected.

        - ordre pas commence (Nouveau) ou deja annule -> ACCEPTED (annule) ;
        - preparation en cours (Picking -> Pret)     -> PENDING : l'entrepot
          confirme ou refuse, la decision part sur /cancellation ;
        - deja expedie                               -> REJECTED."""
        order_id = data['orderId']
        reason = data.get('reason') or False
        order = self.search([('name', '=', order_id)], limit=1)
        if not order:
            # Annulation recue avant l'ordre : on garde une trace annulee.
            order = self.create({
                'name': order_id, 'state': 'cancelled', 'cancel_reason': reason,
                'cancelled_at': fields.Datetime.now(),
                'last_event_id': event.event_id,
            })
            return order, 'ACCEPTED', "Ordre %s inconnu : trace annulee creee." % order_id
        if order.state == 'cancelled':
            return order, 'ACCEPTED', "Ordre %s deja annule." % order_id
        if order.state == 'dispatched':
            raise SkyboxEventRejected(
                'ALREADY_DISPATCHED', "Ordre %s deja expedie." % order_id)
        if order.state == 'new':
            order.write({'last_event_id': event.event_id})
            order._do_cancel(reason)
            return order, 'ACCEPTED', "Ordre %s annule." % order_id

        # Preparation en cours : demande d'arret, a decider par l'entrepot.
        # Une nouvelle demande apres un refus est une nouvelle demande.
        order.write({
            'cancel_state': 'requested',
            'cancel_reason': reason,
            'cancel_requested_by': data.get('requestedBy') or False,
            'cancel_requested_at': fields.Datetime.now(),
            'cancel_reached_step': data.get('reachedStep') or False,
            'cancel_decision': False,
            'cancel_refuse_message': False,
            'cancel_sync_message': False,
            'last_event_id': event.event_id,
        })
        order.message_post(body=(
            "Shiplik demande l'arret de l'ordre (%s) : %s. Etapes bloquees : "
            "confirmez l'annulation (colis remis en stock) ou refusez-la."
            % (data.get('requestedBy') or 'Shiplik', reason or 'sans motif')))
        return order, 'PENDING', "Ordre %s : annulation demandee, decision de l'entrepot a venir." % order_id

    def _cancel_target(self):
        """Ordre connu de Skybox : la commande groupee pour un de ses ordres."""
        self.ensure_one()
        return self.parent_id or self

    @api.depends('cancel_state', 'parent_id.cancel_state')
    def _compute_cancel_blocked(self):
        for order in self:
            order.cancel_blocked = order._cancel_blocked()

    def _cancel_blocked(self):
        self.ensure_one()
        return self._cancel_target().cancel_state == 'requested'

    def _do_cancel(self, reason=False):
        """Annule l'ordre (et les ordres d'une commande groupee) ; les colis
        deja preleves sont remis a leur emplacement (RETURN_TO_STORAGE)."""
        now = fields.Datetime.now()
        for order in self:
            orders = order | order.child_ids.filtered(
                lambda c: c.state not in ('cancelled', 'dispatched'))
            for rec in orders.filtered(lambda o: not o.is_group):
                rec._return_to_stock()
            vals = {
                'state': 'cancelled',
                'cancelled_at': now,
                'cancel_state': False,
                'cancel_decision': False,
                'sync_state': 'none',
                'pending_status': False,
            }
            if reason:
                vals['cancel_reason'] = reason
            orders.write(vals)

    def _return_to_stock(self):
        """Colis preleves d'un ordre annule : retour a leur emplacement."""
        self.ensure_one()
        zone = STEP_ZONE.get(self.state)
        if not zone:
            return
        Movement = self.env['skybox.movement']
        for line in self.line_ids.filtered(lambda l: l.pick_state == 'PICKED'):
            Movement._record(
                'RETURN_TO_STORAGE', line.tracking_number,
                line._current_position(),
                {'zoneCode': Movement._zone(zone)},
                warehouse_code=self.warehouse_code,
                preparation_order_id=self.id,
                partner_reference=self.reference or self.name,
                notes="Ordre annule : colis remis en stock")
        self.message_post(body="Ordre annule : colis preleves remis a leur emplacement.")

    def action_cancel_confirm(self):
        """L'entrepot accepte la demande d'annulation de Skybox."""
        return self._decide_cancel('CANCELLED')

    def action_cancel_refuse(self):
        """L'entrepot refuse la demande : la preparation continue."""
        return self._decide_cancel('REFUSED')

    def _decide_cancel(self, decision):
        for order in self:
            target = order._cancel_target()
            if target.cancel_state != 'requested':
                raise UserError(_("No pending cancellation request on %s.") % target.name)
            target.write({'cancel_decision': decision})
            target._send_cancellation()
        return self.mapped(lambda o: o._cancel_target())._sync_notification(cancel=True)

    def _cancel_payload(self):
        self.ensure_one()
        payload = {
            'decision': self.cancel_decision,
            'operator': self.env.user.name,
            'occurredAt': format_skybox_datetime(self.env),
        }
        if self.cancel_decision == 'REFUSED':
            payload['reasonCode'] = REFUSE_CODE.get(self.state, 'PREPARATION_UNDER_WAY')
            payload['message'] = self.cancel_refuse_message or "Preparation deja %s." % (
                dict(self._fields['state']._description_selection(self.env)).get(self.state, self.state))
        return payload

    def _send_cancellation(self):
        """POST {URL Skybox}/v1/integrations/wms/preparation-orders/{orderId}/cancellation
        Erreur passagere (reseau, 401, 5xx) : decision gardee, le cron renvoie."""
        self.ensure_one()
        decision = self.cancel_decision
        if not decision:
            return
        key, base = self.env['skybox.api.key']._skybox_wms_base()
        if not key:
            self.cancel_sync_message = ("Aucune API externe Shiplik configuree "
                                        "(Configuration > API management).")
            return
        auth_headers, params = key._build_request()
        headers = {'Content-Type': 'application/json'}
        headers.update(auth_headers)
        payload = self._cancel_payload()
        try:
            response = requests.post(base + CANCEL_PATH % self.name, json=payload,
                                     headers=headers, params=params, timeout=15)
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Skybox cancellation %s %s : %s", self.name, decision, exc)
            self.cancel_sync_message = "Shiplik injoignable, nouvel essai automatique: %s" % exc
            return
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        code = response.status_code
        err = body.get('errorCode') or body.get('code') or ''
        message = body.get('message') or ''
        current = body.get('status') or body.get('currentStatus') or ''

        if 200 <= code < 300 or (code == 409 and err == 'NO_CANCELLATION'):
            if current == 'CANCELLED':
                reason = self.cancel_reason or "Annulation demandee par Shiplik"
                self.cancel_sync_message = "Annulation confirmee par Shiplik."
                self._do_cancel(reason)
                self.message_post(body="Annulation confirmee a Shiplik (%s)." % self.env.user.name)
                return
            if code == 409:
                note = ("Shiplik n'a plus d'annulation en attente (etat Shiplik: %s)."
                        % (current or '-'))
                state = False
            else:
                note = "Refus enregistre par Shiplik : la preparation continue (%s)." % (
                    current or '-')
                state = 'refused'
            self.write({'cancel_state': state, 'cancel_decision': False,
                        'cancel_sync_message': note})
            self.message_post(body=note)
            if self.pending_status:
                # Etape bloquee pendant la demande : on la renvoie.
                self.sync_state = 'pending'
                self._send_status()
            return
        if code in (400, 404, 409):
            reason = "Decision %s refusee par Shiplik - HTTP %s %s : %s" % (
                decision, code, err, message)
            self.write({'cancel_decision': False, 'cancel_sync_message': reason})
            self.message_post(body=reason)
            return
        self.cancel_sync_message = "HTTP %s %s, nouvel essai automatique." % (
            code, message or response.reason)

    # ------------------------------------------------------------------
    # Avancement Odoo -> Skybox (guide v2, section 11)
    # ------------------------------------------------------------------
    def _check_open(self):
        for order in self:
            if order._cancel_blocked():
                raise UserError(
                    _("Shiplik requests the cancellation of order %s: confirm or refuse the cancellation before continuing.")
                    % order._cancel_target().name)
            if order.state == 'cancelled':
                raise UserError(_("Order %s is cancelled.") % order.name)
            if order.state == 'dispatched':
                raise UserError(_("Order %s is already shipped.") % order.name)

    def _go_to(self, step):
        """Passe a l'etape `step` (jamais en arriere) et l'envoie a Skybox."""
        self._check_open()
        for order in self:
            if STEP_RANK[step] <= STEP_RANK[order.state]:
                raise UserError(
                    _("Cannot go back: order %s is already %s.")
                    % (order.name, dict(order._fields['state']._description_selection(order.env))[order.state]))
            if order.is_batch:
                # Un batch ne dialogue pas avec Skybox : il repercute le picking
                # sur les ordres Skybox sources de ses colis.
                order.write({'state': step, 'has_exception': False})
                order._batch_propagate(step)
                continue
            if order.parent_id:
                # Ordre d'une commande groupee : Skybox ne le connait pas, c'est
                # la commande groupee qui envoie l'etape quand tous ses ordres
                # y sont.
                if step == 'dispatched':
                    raise UserError(
                        _("Shipping is done on the grouped order %s (a single carton).") % order.parent_id.name)
                order.write({'state': step, 'has_exception': False})
                order._step_movements(step)
                continue
            order.write({
                'state': step,
                'has_exception': False,
                'pending_status': STEP_CODE[step],
                'sync_state': 'pending',
            })
            if order.is_group:
                if step == 'dispatched':
                    kids = order.child_ids.filtered(
                        lambda c: c.state not in ('dispatched', 'cancelled'))
                    kids.write({'carrier': order.carrier,
                                'carrier_tracking_number': order.carrier_tracking_number,
                                'package_code': order.package_code})
                    for kid in kids:
                        kid.write({'state': 'dispatched', 'has_exception': False})
                        kid._step_movements('dispatched')
            else:
                order._step_movements(step)
            order._send_status()
        self.mapped('parent_id')._sync_from_children()
        return self.filtered(lambda o: not o.parent_id)._sync_notification()

    def _sync_from_children(self):
        """Commande groupee : etape envoyee a Skybox d'apres ses ordres.
        PICKING des qu'un ordre commence (Skybox ne peut plus annuler) ;
        PICKED / PACKED / PRET quand tous les ordres y sont. L'expedition
        se fait sur la commande groupee."""
        for group in self.filtered('is_group'):
            if group.state in ('dispatched', 'cancelled'):
                continue
            kids = group.child_ids.filtered(lambda c: c.state != 'cancelled')
            if not kids:
                continue
            ranks = [STEP_RANK[k.state] for k in kids]
            target = min(ranks)
            if max(ranks) >= STEP_RANK['picking']:
                target = max(target, STEP_RANK['picking'])
            target = min(target, STEP_RANK['ready'])
            step = STEPS[target][0]
            if STEP_RANK[step] > STEP_RANK[group.state]:
                group._go_to(step)

    # Mouvements d'entrepot envoyes a chaque etape (colis preleves).
    STEP_MOVEMENTS = {
        'packed': ('PACKING', 'PICKING'),
        'ready': ('STAGING', 'PACKING'),
        'dispatched': ('DISPATCH', 'STAGING'),
    }

    def _step_movements(self, step):
        """Packed / Pret / Expedie : un mouvement par colis preleve, de la
        zone de l'etape precedente vers celle de l'etape."""
        self.ensure_one()
        if step not in self.STEP_MOVEMENTS:
            return
        Movement = self.env['skybox.movement']
        movement_type, previous = self.STEP_MOVEMENTS[step]
        notes = False
        if step == 'dispatched':
            notes = "Remis a %s - suivi %s" % (
                self.carrier or '', self.carrier_tracking_number or '')
        for line in self.line_ids.filtered(lambda l: l.pick_state != 'MISSING'):
            Movement._record(
                movement_type, line.tracking_number,
                {'zoneCode': Movement._zone(movement_type)},
                {'zoneCode': Movement._zone(previous)},
                warehouse_code=self.warehouse_code,
                preparation_order_id=self.id,
                partner_reference=self.reference or self.name,
                notes=notes)

    def action_picking(self):
        return self._go_to('picking')

    def action_picked(self):
        for order in self:
            order.line_ids.filtered(lambda l: not l.pick_state).write(
                {'pick_state': 'PICKED'})
        return self._go_to('picked')

    def _autoadvance_picked(self):
        """Passe l'ordre en Picked des que tous ses colis sont scannes.
        Appele apres un scan : un ordre reste en Picking tant qu'il lui reste
        un colis non preleve, puis bascule en Picked automatiquement."""
        for order in self:
            if (order.state in ('new', 'picking')
                    and order.line_ids
                    and all(l.pick_state for l in order.line_ids)
                    and not order._cancel_blocked()):
                order.action_picked()

    def _fill_picked(self):
        """Etape Packed / Pret / Expedie sans passer par Picked : les colis
        pas encore scannes sont preleves."""
        for order in self.filtered(lambda o: not o.is_group):
            order.line_ids.filtered(lambda l: not l.pick_state).write(
                {'pick_state': 'PICKED'})

    def action_packed(self):
        self._check_open()
        self._fill_picked()
        # Code carton : laisse vide, saisi par l'agent via l'API
        # (/skybox/api/order/carton) - jamais la reference PREP.
        res = self._go_to('packed')
        # Emballe : les colis sortent de leur bag de picking...
        self.line_ids.filtered('picking_bag_id').write({'picking_bag_id': False})
        # ... et de leur batch (l'ordre passe dans la colonne Packed du tableau).
        self._leave_batch()
        return res

    def _leave_batch(self):
        """Ordre Skybox emballe : tous ses colis sortent de leur batch."""
        self.filtered(lambda o: not o.is_batch).mapped('line_ids')._leave_batch()

    def action_ready(self):
        self._check_open()
        self._fill_picked()
        return self._go_to('ready')

    def action_dispatched(self):
        for order in self:
            if order.state != 'ready':
                raise UserError(
                    _("Order %s must be Ready to ship before being shipped.") % order.name)
            if not order.carrier or not order.carrier_tracking_number:
                raise UserError(
                    _("Fill in the carrier and the carrier tracking number before shipping: it becomes the customer's tracking number."))
        return self._go_to('dispatched')

    def action_exception(self):
        self._check_open()
        for order in self:
            if not order.exception_code or not order.exception_message:
                raise UserError(
                    _("Fill in the exception code and message."))
            if order.parent_id:
                # Remontee a Skybox via la commande groupee.
                order.has_exception = True
                group = order.parent_id
                group.write({
                    'exception_code': order.exception_code,
                    'exception_message': "%s (%s)" % (order.exception_message, order.name),
                })
                group.action_exception()
                continue
            order.write({
                'has_exception': True,
                'pending_status': 'EXCEPTION',
                'sync_state': 'pending',
            })
            order._send_status()
        return self._sync_notification()

    def action_reset_new(self):
        """Ordre annule -> de nouveau 'Nouveau' (picking a refaire)."""
        Line = self.env['skybox.preparation.order.line']
        for order in self.filtered(lambda o: o.state == 'cancelled'):
            if order.parent_id and order.parent_id.state == 'cancelled':
                raise UserError(
                    _("This order belongs to the cancelled grouped order %s: reset the grouped order to New.") % order.parent_id.name)
            orders = order | order.child_ids.filtered(lambda c: c.state == 'cancelled')
            # Un colis ne peut etre que dans un seul ordre en cours.
            for line in orders.filtered(lambda o: not o.is_group).line_ids:
                other = Line.search([
                    ('id', '!=', line.id),
                    ('tracking_number', '=ilike', line.tracking_number or ''),
                    ('order_id.is_group', '=', False),
                    ('order_id.state', 'in', ('new', 'picking', 'picked', 'packed', 'ready')),
                ], limit=1)
                if line.tracking_number and other:
                    raise UserError(
                        _("Parcel %s is already in the ongoing order %s.")
                        % (line.tracking_number, other.order_id.name))
            for rec in orders:
                rec.line_ids.with_context(skybox_group_sync=True).write({'pick_state': False})
                rec.write({
                    'state': 'new',
                    'cancel_reason': False,
                    'cancelled_at': False,
                    'has_exception': False,
                    'sync_state': 'none',
                    'pending_status': False,
                    'sync_message': False,
                    'cancel_state': False,
                    'cancel_decision': False,
                    'agent_id': False if rec.is_group else self._next_picker().id,
                })
                rec.message_post(body="Ordre remis en Nouveau par %s." % self.env.user.name)
        return True

    def action_resend(self):
        for order in self.filtered('pending_status'):
            order._send_status()
        return self._sync_notification()

    # ------------------------------------------------------------------
    # Batches (vagues de picking)
    # ------------------------------------------------------------------
    @api.model
    def _batch_size(self):
        """Nombre de colis par batch automatique (Parametres > Skybox).
        0 (ou moins) = pas de creation automatique."""
        value = self.env['ir.config_parameter'].sudo().get_param(
            BATCH_SIZE_PARAM, DEFAULT_BATCH_SIZE)
        try:
            return max(int(value), 0)
        except (TypeError, ValueError):
            return DEFAULT_BATCH_SIZE

    def _line_copy_vals(self, line):
        """Valeurs d'une ligne de colis, recopiees pour un batch."""
        return {f: (line[f].id if line._fields[f].type == 'many2one'
                    else line[f]) for f in self.LINE_COPY_FIELDS}

    @api.model
    def _ready_source_lines(self):
        """Colis prets a etre regroupes dans un batch : dans un ordre Skybox
        pas encore commence (Nouveau), pas deja dans un batch, et localises
        dans l'entrepot (ranges en Stored ou encore dans un bag)."""
        Line = self.env['skybox.preparation.order.line']
        lines = Line.search([
            ('order_id.is_batch', '=', False),
            ('order_id.is_group', '=', False),
            ('order_id.state', '=', 'new'),
            ('batched', '=', False),
        ], order='id')
        # Position connue : range dans un bin (Stored) ou encore dans un bag.
        return lines.filtered(
            lambda l: l.wh_location_id or l.wh_bag_id or l.bag_id
            or l.current_bag_code)

    def _make_batch(self, source_lines):
        """Cree un batch (vague de picking) avec les colis `source_lines`.
        Ignore les colis deja dans un batch. Retourne le batch (ou vide)."""
        source_lines = source_lines.filtered(
            lambda l: not l.batched and not l.order_id.is_batch
            and l.order_id.state == 'new')
        if not source_lines:
            return self.browse()
        name = self.env['ir.sequence'].next_by_code(
            'skybox.preparation.batch') or "BATCH/%s" % len(source_lines)
        first = source_lines[0].order_id
        batch = self.create({
            'name': name,
            'is_batch': True,
            'order_type': 'BATCH',
            'warehouse_id': first.warehouse_id.id,
            'warehouse_code': first.warehouse_code,
            'total_parcels': len(source_lines),
            'total_weight': sum(source_lines.mapped('weight')),
            'line_ids': [(0, 0, dict(self._line_copy_vals(line),
                                     source_order_id=line.order_id.id,
                                     source_line_id=line.id))
                         for line in source_lines],
        })
        source_lines.write({'batched': True})
        source_lines.order_id.write({'batch_id': batch.id})
        batch.message_post(body="Batch cree avec %s colis (%s)." % (
            len(source_lines),
            ", ".join(sorted(set(source_lines.mapped('order_id.name'))))))
        return batch

    @api.model
    def _cron_autobatch(self):
        """Cree automatiquement des batches de N colis (Parametres > Skybox)
        des qu'assez de colis prets s'accumulent."""
        size = self._batch_size()
        if size <= 0:
            return
        ready = self._ready_source_lines()
        while len(ready) >= size:
            chunk = ready[:size]
            self._make_batch(chunk)
            ready -= chunk

    def _batch_propagate(self, step):
        """Repercute l'avancement d'un batch sur les ordres Skybox sources :
        - picking : les ordres sources passent en Picking (Skybox ne peut plus
          les annuler) ;
        - picked  : l'etat de prelevement est recopie sur les colis des ordres
          sources ; un ordre source passe en Picked quand tous ses colis
          (dans ce batch ou un autre) sont preleves."""
        self.ensure_one()
        sources = self.line_ids.source_order_id
        if step == 'picking':
            for src in sources.filtered(lambda s: s.state == 'new'):
                src.action_picking()
        elif step == 'picked':
            for line in self.line_ids.filtered('source_line_id'):
                line.source_line_id.with_context(skybox_group_sync=True).write(
                    {'pick_state': line.pick_state or 'PICKED'})
            for src in sources:
                if src.state in ('new', 'picking') and all(
                        l.pick_state for l in src.line_ids):
                    src.action_picked()

    def action_batch_start(self):
        """Demarre le picking du batch (Pas pret -> En cours)."""
        return self.filtered(lambda b: b.is_batch and b.state == 'new') \
            .action_picking()

    def action_batch_done(self):
        """Termine le batch : tous ses colis sont preleves (-> Termine)."""
        batches = self.filtered(lambda b: b.is_batch and b.state in ('new', 'picking'))
        return batches.action_picked()

    def action_batch_cancel(self):
        """Annule un batch : ses colis redeviennent regroupables."""
        for batch in self.filtered('is_batch'):
            batch.line_ids.source_line_id.filtered(
                lambda l: not l.pick_state).write({'batched': False})
            batch.line_ids.source_order_id.filtered(
                lambda o: o.batch_id == batch).write({'batch_id': False})
            batch.write({'state': 'cancelled', 'cancelled_at': fields.Datetime.now()})
            batch.message_post(body="Batch annule par %s." % self.env.user.name)
        return True

    def _sync_notification(self, cancel=False):
        """Resultat de l'envoi en notification discrete (bus), sans action
        client : le bouton renvoie True, le formulaire se met a jour sur
        place. Le detail reste visible sur la fiche (Envoi Skybox)."""
        for order in self:
            if cancel:
                ok = not order.cancel_decision
                message = order.cancel_sync_message
            else:
                ok = order.sync_state == 'sent'
                message = order.sync_message
            self.env.user._bus_send('simple_notification', {
                'title': "Shiplik" if ok else "Envoi Shiplik",
                'message': "%s : %s" % (order.name, message or ''),
                'type': 'success' if ok else 'warning',
                'sticky': False,
            })
        return True

    def _alert_managers(self, message):
        """Activite "A faire" pour les responsables Skybox : un envoi refuse
        par Skybox demande une action humaine."""
        self.ensure_one()
        group = self.env.ref('skybox_custom.group_skybox_manager',
                             raise_if_not_found=False)
        users = group.sudo().users.filtered('active') if group else self.env['res.users']
        todo = self.env.ref('mail.mail_activity_data_todo', raise_if_not_found=False)
        for user in users[:5]:
            try:
                self.sudo().activity_schedule(
                    activity_type_id=todo.id if todo else False,
                    summary="Envoi Shiplik refuse",
                    note=message, user_id=user.id)
            except Exception:  # noqa: BLE001
                _logger.exception("Skybox : alerte responsable impossible (%s)", self.name)

    def _status_payload(self, status):
        self.ensure_one()
        payload = {
            'status': status,
            'partnerOrderRef': self.reference,
            'operator': self.env.user.name,
            'occurredAt': format_skybox_datetime(self.env),
        }
        if status != 'PICKING' and any(self.line_ids.mapped('pick_state')):
            payload['parcels'] = [
                {'trackingNumber': line.tracking_number,
                 'state': line.pick_state or 'PICKED'}
                for line in self.line_ids if line.tracking_number]
        if status in ('PACKED', 'READY_FOR_DISPATCH', 'DISPATCHED') and self.package_code:
            payload['package'] = {'packageCode': self.package_code}
        if status == 'DISPATCHED':
            payload['dispatch'] = {
                'carrier': self.carrier,
                'carrierTrackingNumber': self.carrier_tracking_number,
            }
        if status == 'EXCEPTION':
            payload['exception'] = {'reasonCode': self.exception_code,
                                    'message': self.exception_message}
        return payload

    def _send_status(self):
        """POST {URL Skybox}/v1/integrations/wms/preparation-orders/{orderId}/status
        Erreur passagere (reseau, 401, 5xx) : reste 'A envoyer', le cron renvoie.
        Erreur definitive (400, 404, 409) : passe en Erreur."""
        self.ensure_one()
        status = self.pending_status
        if not status:
            return
        key, base = self.env['skybox.api.key']._skybox_wms_base()
        now = fields.Datetime.now()
        if not key:
            self.write({'sync_message': "Aucune API externe Shiplik configuree "
                                        "(Configuration > API management).",
                        'sync_date': now})
            return
        auth_headers, params = key._build_request()
        headers = {'Content-Type': 'application/json'}
        headers.update(auth_headers)
        url = base + STATUS_PATH % self.name
        try:
            response = requests.post(url, json=self._status_payload(status),
                                     headers=headers, params=params, timeout=15)
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Skybox status %s %s : %s", self.name, status, exc)
            self.write({'sync_message': "Shiplik injoignable, nouvel essai "
                                        "automatique: %s" % exc,
                        'sync_date': now})
            return
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        code = response.status_code
        message = body.get('message') or ''
        if 200 <= code < 300:
            self.write({
                'sync_state': 'sent', 'pending_status': False,
                'last_sent_status': status, 'sync_date': now,
                'sync_message': "%s accepte par Shiplik%s." % (
                    status, " (deja recu)" if body.get('duplicate') else ''),
            })
            return
        err = body.get('errorCode') or body.get('code')
        if code == 409 and err == 'ORDER_CANCELLED':
            # Ordre annule ou en cours d'annulation chez Skybox : l'etape
            # reste a envoyer (reprise si l'annulation est refusee) et
            # l'entrepot decide (Confirmer l'annulation / Refuser).
            vals = {'sync_date': now,
                    'sync_message': "Etape %s bloquee : ordre annule ou en cours "
                                    "d'annulation chez Shiplik. %s" % (status, message)}
            if self.cancel_state != 'requested':
                vals.update({
                    'cancel_state': 'requested',
                    'cancel_requested_at': now,
                    'cancel_reached_step': self.last_sent_status or False,
                    'cancel_decision': False,
                    'cancel_reason': self.cancel_reason or (
                        "Shiplik a refuse l'etape %s (ORDER_CANCELLED)." % status),
                })
            self.write(vals)
            self.message_post(body=vals['sync_message'])
            return
        if code in (400, 404, 409):
            # Refus definitif de Skybox : l'ordre n'est PAS annule (un payload
            # refuse, un bug, ne doit pas annuler une vraie commande client).
            # Envoi en Erreur, etape gardee (bouton Renvoyer apres correction),
            # responsables alertes.
            extra = (" (etat Shiplik: %s)" % body.get('current')
                     if body.get('current') else '')
            reason = "Envoi %s refuse par Shiplik - HTTP %s %s : %s%s" % (
                status, code, err or '', message, extra)
            self.write({
                'sync_state': 'error', 'sync_date': now, 'sync_message': reason,
            })
            self.message_post(body=reason)
            self._alert_managers(reason)
            return
        # 401 / 5xx : passager, on garde l'etape a envoyer.
        self.write({
            'sync_date': now,
            'sync_message': "HTTP %s %s, nouvel essai automatique." % (
                code, message or response.reason),
        })

    @api.model
    def _cron_resend_status(self):
        """Renvoie les decisions d'annulation et les etapes pas encore
        acceptees par Skybox (etapes bloquees pendant une demande
        d'annulation)."""
        for order in self.search([('cancel_decision', '!=', False)]):
            order._send_cancellation()
        for order in self.search([('sync_state', '=', 'pending'),
                                  ('pending_status', '!=', False),
                                  ('cancel_state', '!=', 'requested')]):
            order._send_status()


class SkyboxPreparationOrderLine(models.Model):
    _name = 'skybox.preparation.order.line'
    _description = "Preparation order parcel"

    order_id = fields.Many2one(
        comodel_name='skybox.preparation.order', string="Order",
        required=True, ondelete='cascade', index=True,
    )
    # --- Batch (vague de picking) ---
    batched = fields.Boolean(
        string="In a batch", index=True, copy=False,
        help="This parcel is already in a batch: it cannot be put in another one.")
    source_order_id = fields.Many2one(
        comodel_name='skybox.preparation.order', string="Source order",
        index=True, ondelete='cascade',
        help="For a batch line: the Shiplik order the parcel comes from.")
    source_line_id = fields.Many2one(
        comodel_name='skybox.preparation.order.line', string="Source line",
        index=True, ondelete='cascade')
    tracking_number = fields.Char(string="Tracking number")
    parcel_id = fields.Many2one(comodel_name='skybox.parcel', string="Parcels")
    order_state = fields.Selection(related='order_id.state', string="Order status")
    order_partner_id = fields.Many2one(related='order_id.partner_id', string="Customer")
    order_agent_id = fields.Many2one(related='order_id.agent_id', string="Picker")
    order_carrier = fields.Char(related='order_id.carrier', string="Carrier")
    order_carrier_tracking = fields.Char(
        related='order_id.carrier_tracking_number', string="Carrier tracking")
    order_dispatched_at = fields.Datetime(
        related='order_id.write_date', string="Shipped on")
    skybill_number = fields.Char(string="Skybill")
    current_bag_code = fields.Char(string="Current bag")
    bag_id = fields.Many2one(comodel_name='stock.quant.package', string="Bag (Odoo)")
    # Bag ou le colis preleve a ete mis pour le picking (bouton "Mettre dans
    # un bag" du batch, ex. PICKING-01). Vide quand l'ordre est emballe :
    # le colis quitte alors le bag pour son carton.
    # Ligne de batch : colis emballe, sorti du batch (le batch garde la
    # ligne pour l'historique ; il disparait du tableau quand toutes ses
    # lignes sont sorties).
    batch_left = fields.Boolean(string="Left the batch (packed)", copy=False,
                                index=True, readonly=True)
    picking_bag_id = fields.Many2one(
        comodel_name='stock.quant.package', string="Picking bag",
        index=True, copy=False)
    zone_code = fields.Char(string="Zone")
    aisle_code = fields.Char(string="Aisle")
    rack_code = fields.Char(string="Rack")
    location_code = fields.Char(string="Location")
    location_id = fields.Many2one(
        comodel_name='stock.location', string="Location (Odoo)")
    weight = fields.Float(string="Weight (kg)", digits=(12, 3))
    length_cm = fields.Float(string="Length (cm)")
    width_cm = fields.Float(string="Width (cm)")
    height_cm = fields.Float(string="Height (cm)")
    fragile = fields.Boolean(string="Fragile")
    pick_state = fields.Selection(
        selection=[
            ('PICKED', "Picked"),
            ('MISSING', "Missing"),
            ('DAMAGED', "Damaged"),
        ],
        string="Picking state",
    )

    parcel_state = fields.Selection(
        selection=lambda self: self.env['skybox.preparation.order']._fields['state'].selection,
        string="Status", compute='_compute_parcel_state',
        help="Where the parcel stands: New while its order / batch has not started (even if still in a bag), Picking during picking until it is scanned, Picked once scanned by the app; beyond that, the status of its order (for a grouped order, the grouped order containing the parcel).")
    parcel_order_id = fields.Many2one(
        comodel_name='skybox.preparation.order', string="Parcel order",
        compute='_compute_parcel_state')

    @api.depends('order_id.state', 'order_id.child_ids.state', 'pick_state',
                 'order_id.child_ids.line_ids.pick_state', 'tracking_number')
    def _compute_parcel_state(self):
        for line in self:
            order = line.order_id
            scanned = line.pick_state
            if order.is_group:
                tn = (line.tracking_number or '').lower()
                child = order.child_ids.filtered(lambda c: any(
                    (l.tracking_number or '').lower() == tn for l in c.line_ids))[:1]
                if child:
                    order = child
                    # Le scan est porte par la ligne de l'ordre enfant.
                    scanned = child.line_ids.filtered(
                        lambda l: (l.tracking_number or '').lower() == tn)[:1].pick_state
            line.parcel_order_id = order
            # Ordre / batch pas commence : Nouveau (meme si le colis est encore
            # dans un bag). Pendant le picking, le statut suit le scan :
            # Picking tant qu'il n'est pas preleve, Picked une fois scanne.
            if order.state in ('new', 'picking') and scanned:
                line.parcel_state = 'picked'
            elif order.state == 'new':
                line.parcel_state = 'new'
            elif order.state == 'picking':
                line.parcel_state = 'picking'
            else:
                line.parcel_state = order.state

    wh_location_id = fields.Many2one(
        comodel_name='stock.location', string="Location in the WH",
        compute='_compute_wh_location',
        help="Bin where the parcel is stored in Odoo (reception in Stored status).")
    wh_bag_id = fields.Many2one(
        comodel_name='stock.quant.package', string="Bag in the WH",
        compute='_compute_wh_location',
        help="Bag where the parcel is if it is not stored yet.")

    current_place = fields.Char(
        string="Current location", compute='_compute_wh_location',
        help="Bin where the parcel is stored; if not stored yet, the bag it is in.")

    def _compute_wh_location(self):
        Picking = self.env['stock.picking'].sudo()
        for line in self:
            tracking = line.tracking_number or line.parcel_id.tracking_number
            picking = line.parcel_id.picking_id or (Picking.search([
                ('picking_type_code', '=', 'incoming'),
                ('tracking_number', '=ilike', tracking),
                ('state', '!=', 'cancel'),
            ], limit=1) if tracking else Picking)
            stored = picking.skybox_status == 'stored'
            line.wh_location_id = picking.location_dest_id if stored else False
            line.wh_bag_id = picking.bag if picking and not stored else False
            # Colis preleve : il a quitte son bin, il est dans le bag du
            # picking (le bin de reception n'est plus sa position).
            pick_bag = line.bag_id.name or line.current_bag_code
            if line.pick_state == 'PICKED' and pick_bag:
                line.current_place = "Bag %s" % pick_bag
            elif line.wh_location_id:
                line.current_place = line.wh_location_id.complete_name
            else:
                bag = line.wh_bag_id.name or line.current_bag_code
                line.current_place = ("Bag %s" % bag) if bag else False

    def _leave_batch(self):
        """Colis emballe (etiquette Express, ou ordre Packed) : il sort de son
        batch -> carte a part dans la colonne Packed du tableau. Le batch
        garde la ligne (historique : Skybill, suivi Express, qui a fait le
        batch) ; quand tous ses colis sont sortis, il disparait du tableau
        mais reste consultable (Track order)."""
        lines = self.filtered(lambda l: not l.order_id.is_batch)
        if not lines:
            return
        # Le packer a sorti le colis de son bag : le bag se vide colis par
        # colis ; vide, il redevient libre pour un autre picker.
        lines.filtered('picking_bag_id').sudo().write({'picking_bag_id': False})
        Line = self.env['skybox.preparation.order.line'].sudo()
        batch_lines = Line.search([('order_id.is_batch', '=', True),
                                   ('source_line_id', 'in', lines.ids),
                                   ('batch_left', '=', False)])
        if not batch_lines:
            return
        batch_lines.write({'batch_left': True})
        for batch in batch_lines.mapped('order_id'):
            moved = batch_lines.filtered(lambda l, b=batch: l.order_id == b)
            body = "Emballe, sorti du batch : %s" % ", ".join(
                "%s (%s)" % (l.tracking_number or '-', l.source_order_id.name or '-')
                for l in moved)
            if not batch.line_ids.filtered(lambda l: not l.batch_left):
                body += "<br/>Batch termine : tous ses colis sont emballes."
            batch.message_post(body=body)

    def _current_position(self):
        """Position du colis donnee par Skybox dans l'ordre."""
        self.ensure_one()
        return {
            'bagCode': self.current_bag_code,
            'zoneCode': self.zone_code,
            'aisleCode': self.aisle_code,
            'rackCode': self.rack_code,
            'locationCode': self.location_code,
        }

    def _odoo_position(self):
        """Position reelle du colis dans Odoo avant le prelevement : bin si
        la reception est stockee, sinon le bag ou elle se trouve (ex.
        PROCESSING-01) ; a defaut, la position donnee par Skybox."""
        self.ensure_one()
        if self.wh_location_id:
            return self.wh_location_id._skybox_position()
        if self.wh_bag_id:
            return {'bagCode': self.wh_bag_id.name}
        return self._current_position()

    def _leave_reception_bag(self):
        """Colis preleve : il sort du bag ou il attendait (PROCESSING-01...),
        qui ne le liste plus ; historique de la reception."""
        Picking = self.env['stock.picking'].sudo()
        for line in self:
            tracking = line.tracking_number or line.parcel_id.tracking_number
            if not tracking:
                continue
            picking = line.parcel_id.picking_id or Picking.search([
                ('picking_type_code', '=', 'incoming'),
                ('tracking_number', '=ilike', tracking),
                ('state', '!=', 'cancel'),
            ], limit=1)
            if (picking and picking.bag
                    and picking.skybox_status in ('receipt', 'processed')):
                old_bag = picking.bag
                picking.bag = False
                picking._log_history(
                    'moved', bag=old_bag,
                    note="Preleve (ordre %s) : sorti du bag %s" % (
                        line.order_id.name, old_bag.name))
                # Le colis reste physiquement dans ce bag tant que le picker
                # ne le met pas dans un autre bag (scan avec "bag") : il est
                # emballable depuis ce bag (/skybox/api/pack/bag).
                source = line.source_line_id or line
                if not source.picking_bag_id:
                    vals = {'picking_bag_id': old_bag.id, 'bag_id': old_bag.id,
                            'current_bag_code': old_bag.name}
                    source.write(vals)
                    if source != line:
                        line.write({'bag_id': old_bag.id,
                                    'current_bag_code': old_bag.name})

    def write(self, vals):
        old = {l.id: l.pick_state for l in self} if 'pick_state' in vals else {}
        # Position reelle AVANT le prelevement (le colis quitte ensuite son bag).
        before = {l.id: l._odoo_position() for l in self} \
            if vals.get('pick_state') in ('PICKED', 'DAMAGED') else {}
        res = super().write(vals)
        if 'pick_state' in vals and not self.env.context.get('skybox_group_sync'):
            # Ordre d'une commande groupee : meme etat sur la ligne du parent
            # (envoye a Skybox avec les etapes de la commande groupee).
            for line in self.filtered('order_id.parent_id'):
                line.order_id.parent_id.line_ids.filtered(
                    lambda g: g.tracking_number == line.tracking_number
                ).with_context(skybox_group_sync=True).write({'pick_state': line.pick_state})
        if (self.env.context.get('skybox_group_sync')
                or not self.filtered(lambda l: not l.order_id.is_group)):
            return res
        if 'pick_state' in vals and vals['pick_state'] in ('PICKED', 'DAMAGED'):
            Movement = self.env['skybox.movement']
            changed = self.filtered(lambda l: old.get(l.id) != l.pick_state)
            for line in changed:
                if line.pick_state == 'PICKED':
                    Movement._record(
                        'PICKING', line.tracking_number,
                        {'zoneCode': Movement._zone('PICKING')},
                        before.get(line.id) or line._current_position(),
                        warehouse_code=line.order_id.warehouse_code,
                        preparation_order_id=line.order_id.id,
                        partner_reference=line.order_id.reference or line.order_id.name)
                else:
                    Movement._record(
                        'EXCEPTION', line.tracking_number,
                        {'zoneCode': Movement._zone('EXCEPTION')},
                        before.get(line.id) or line._current_position(),
                        warehouse_code=line.order_id.warehouse_code,
                        preparation_order_id=line.order_id.id,
                        partner_reference=line.order_id.reference or line.order_id.name,
                        reason_code='DAMAGED',
                        notes="Colis abime constate au picking")
            changed._leave_reception_bag()
        return res

    def action_history(self):
        self.ensure_one()
        return self.order_id._history_popup(
            self.tracking_number or self.parcel_id.tracking_number)

    def action_view_products(self):
        """Popup : articles du colis (tracking)."""
        self.ensure_one()
        tracking = self.tracking_number or self.parcel_id.tracking_number
        parcel = self.parcel_id or self.env['skybox.parcel'].search(
            [('tracking_number', '=ilike', tracking)], limit=1)
        return {
            'type': 'ir.actions.act_window',
            'name': "Produits du colis %s" % (tracking or ''),
            'res_model': 'skybox.parcel.line',
            'view_mode': 'list',
            'views': [(self.env.ref(
                'skybox_custom.view_skybox_parcel_line_products_list').id, 'list')],
            'domain': [('parcel_id', '=', parcel.id)],
            'context': {'create': False, 'edit': False, 'delete': False},
            'target': 'new',
        }

    def action_open_source_order(self):
        """Ouvre l'ordre Skybox d'origine du colis (depuis un batch), pour
        l'emballer / l'expedier."""
        self.ensure_one()
        order = self.source_order_id or self.order_id
        return {
            'type': 'ir.actions.act_window',
            'name': order.name,
            'res_model': 'skybox.preparation.order',
            'res_id': order.id,
            'view_mode': 'form',
            'target': 'current',
        }

    def action_create_batch(self):
        """Cree un batch avec les colis selectionnes (ignore ceux deja dans un
        batch ou dont l'ordre est deja commence)."""
        batch = self.env['skybox.preparation.order']._make_batch(self)
        if not batch:
            raise UserError(
                _("No parcel can be grouped in the selection (already in a batch, or order already started)."))
        return {
            'type': 'ir.actions.act_window',
            'name': "Batch %s" % batch.name,
            'res_model': 'skybox.preparation.order',
            'res_id': batch.id,
            'view_mode': 'form',
            'target': 'current',
        }
