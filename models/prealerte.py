# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class SkyboxPrealerte(models.Model):
    _name = 'skybox.prealerte'
    _description = "Pre-alert"
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'id desc'

    skybox_past = fields.Boolean(
        string="Done (Past orders)", index=True, copy=False, readonly=True,
        help="Shipped: the preparation order is finished, visible only in Past orders.")

    name = fields.Char(
        string="Reference", required=True, default="New",
        copy=False, readonly=True, index=True,
    )

    # --- En-tete ---
    tracking_number = fields.Char(
        string="Carrier tracking number", tracking=True,
    )
    suite_number = fields.Char(
        string="Customer suite", tracking=True,
    )
    courier_id = fields.Many2one(
        comodel_name='skybox.courier', string="Carrier", tracking=True,
    )
    tracking_id = fields.Many2one(
        comodel_name='skybox.tracking', string="Tracking sequence",
        tracking=True, ondelete='set null',
        help="Odoo tracking at the origin of this pre-alert.",
    )
    skybill = fields.Char(string="Skybill", tracking=True)
    partner_id = fields.Many2one(
        comodel_name='res.partner', string="Customer", tracking=True,
        help="Customer linked to the pre-alert (created/updated from the backoffice).",
    )
    partner_ref = fields.Char(
        related='partner_id.ref', string="Customer reference", readonly=True,
    )
    partner_email = fields.Char(
        related='partner_id.email', string="Customer email", readonly=True,
    )
    partner_phone = fields.Char(
        related='partner_id.phone', string="Customer phone", readonly=True,
    )
    currency_id = fields.Many2one(
        comodel_name='res.currency', string="Currency",
        default=lambda self: self.env.company.currency_id,
    )
    declared_value = fields.Monetary(
        string="Declared value", currency_field='currency_id', tracking=True,
    )
    line_total = fields.Monetary(
        string="Items total", currency_field='currency_id',
        compute='_compute_line_total', store=True,
    )
    delivery_date = fields.Date(string="Estimated date", tracking=True)
    notes = fields.Text(string="Notes")

    # --- Articles declares ---
    line_ids = fields.One2many(
        comodel_name='skybox.prealerte.line',
        inverse_name='prealerte_id', string="Declared items",
    )

    # --- Facture ---
    invoice_file = fields.Binary(string="Invoice", attachment=True)
    invoice_filename = fields.Char(string="Invoice file name")

    # --- Matching avec le colis recu ---
    matched_package_ref = fields.Char(string="Received parcel reference")
    matched_weight = fields.Float(string="Measured weight (kg)")
    matched_date = fields.Date(string="Reception date")
    match_notes = fields.Text(string="Matching notes")

    # --- Dimensions constatees (reprises du colis traite par Skybox) ---
    parcel_ids = fields.One2many(
        comodel_name='skybox.parcel', inverse_name='prealerte_id',
        string="Shiplik parcels",
    )
    bag_id = fields.Many2one(
        comodel_name='stock.quant.package', string="Bag", tracking=True,
        compute='_compute_bag', store=True, readonly=False, index=True,
        help="Bag where the parcel is (destination bag sent by Shiplik, otherwise source bag).",
    )

    @api.depends('parcel_ids.destination_bag_id', 'parcel_ids.source_bag_id')
    def _compute_bag(self):
        for rec in self:
            parcel = rec.parcel_ids[:1]
            bag = parcel.destination_bag_id or parcel.source_bag_id
            if bag:
                rec.bag_id = bag

    length_cm = fields.Float(
        string="Length (cm)", compute='_compute_dimensions', store=True,
        readonly=False)
    width_cm = fields.Float(
        string="Width (cm)", compute='_compute_dimensions', store=True,
        readonly=False)
    height_cm = fields.Float(
        string="Height (cm)", compute='_compute_dimensions', store=True,
        readonly=False)
    volumetric_weight = fields.Float(
        string="Volumetric weight (kg)", digits=(12, 3),
        compute='_compute_dimensions', store=True, readonly=False)
    chargeable_weight = fields.Float(
        string="Chargeable weight (kg)", digits=(12, 3),
        compute='_compute_dimensions', store=True, readonly=False)

    processing_state = fields.Selection(
        selection=[
            ('not_processed', "Not processed"),
            ('processed', "Processed"),
        ],
        string="Shiplik processing", default='not_processed', required=True,
        compute='_compute_processing_state', store=True, tracking=True,
        group_expand='_expand_processing_states',
        help="Processed: Shiplik sent the parcel information (PARCEL_PROCESSED / PARCEL_UPDATED event).",
    )

    @api.model
    def _expand_processing_states(self, states, domain):
        return [key for key, _ in self._fields['processing_state'].selection]

    @api.depends('parcel_ids')
    def _compute_processing_state(self):
        for rec in self:
            rec.processing_state = 'processed' if rec.parcel_ids else 'not_processed'

    @api.depends('parcel_ids.length_cm', 'parcel_ids.width_cm',
                 'parcel_ids.height_cm', 'parcel_ids.volumetric_weight',
                 'parcel_ids.chargeable_weight')
    def _compute_dimensions(self):
        for rec in self:
            parcel = rec.parcel_ids[:1]
            if not parcel:
                continue  # garde la saisie manuelle
            rec.length_cm = parcel.length_cm
            rec.width_cm = parcel.width_cm
            rec.height_cm = parcel.height_cm
            rec.volumetric_weight = parcel.volumetric_weight
            rec.chargeable_weight = parcel.chargeable_weight

    @api.model
    def _create_from_backoffice(self, data):
        """Cree une prealerte a partir du JSON renvoye par le backoffice.

        Ignore les doublons (meme numero de tracking deja present).
        """
        tracking = data.get('trackingNumber')
        if not tracking:
            return self.browse()

        suite = data.get('suiteNumber')

        # Tracking Odoo correspondant.
        track_rec = self.env['skybox.tracking'].search(
            [('tracking_number', '=ilike', tracking)], limit=1,
        )
        # Renseigne la suite sur le tracking s'il est vide.
        if suite and track_rec and not track_rec.suite_number:
            track_rec.suite_number = suite

        # Anti-doublon.
        existing = self.search(
            [('tracking_number', '=ilike', tracking)], limit=1,
        )
        if existing:
            if track_rec and not existing.tracking_id:
                existing.tracking_id = track_rec
            return existing

        # Devise (a partir du premier article, sinon devise societe).
        currency = self.env.company.currency_id
        items = data.get('items') or []
        if items and items[0].get('currency'):
            found = self.env['res.currency'].with_context(
                active_test=False,
            ).search([('name', '=', items[0]['currency'])], limit=1)
            if found:
                currency = found

        line_vals = [(0, 0, {
            'description': item.get('description') or '/',
            'quantity': item.get('quantity') or 0.0,
            'unit_value': item.get('unitValue') or 0.0,
            'hs_code': item.get('hsCode'),
            'fragile': bool(item.get('fragile')),
        }) for item in items]

        # Valeur declaree = somme des articles.
        declared_value = sum(
            (item.get('quantity') or 0.0) * (item.get('unitValue') or 0.0)
            for item in items
        )

        # Infos complementaires du colis regroupees dans les notes.
        note_lines = []
        for label, field in [
            ("Entrepot", 'warehouseCode'),
            ("Reference session", 'sessionReference'),
            ("Poids (kg)", 'weightKg'),
            ("Longueur (in)", 'lengthInches'),
            ("Largeur (in)", 'widthInches'),
            ("Hauteur (in)", 'heightInches'),
            ("Etat du colis", 'packageCondition'),
            ("Emplacement temporaire", 'temporaryLocation'),
        ]:
            value = data.get(field)
            if value not in (None, ''):
                note_lines.append("%s: %s" % (label, value))

        return self.create({
            'tracking_number': tracking,
            'suite_number': suite,
            'tracking_id': track_rec.id if track_rec else False,
            'matched_package_ref': data.get('warehouseCode'),
            'matched_weight': data.get('weightKg') or 0.0,
            'declared_value': declared_value,
            'currency_id': currency.id,
            'notes': "\n".join(note_lines),
            'line_ids': line_vals,
        })

    @api.model
    def _find_or_create_partner(self, customer):
        """Trouve le client (par customerId puis email) et met a jour ses infos,
        sinon le cree. Retourne le res.partner (ou vide)."""
        if not customer:
            return self.env['res.partner']
        Partner = self.env['res.partner']
        customer_id = customer.get('customerId')
        email = customer.get('email')
        name = ("%s %s" % (customer.get('firstName') or '',
                           customer.get('lastName') or '')).strip()

        partner = Partner.browse()
        if customer_id:
            partner = Partner.search([('ref', '=', customer_id)], limit=1)
        if not partner and email:
            partner = Partner.search([('email', '=', email)], limit=1)

        vals = {
            'name': name or email or customer_id,
            'email': email,
            'phone': customer.get('phone'),
            'ref': customer_id,
        }
        # N'ecrase pas les champs avec des valeurs vides.
        vals = {k: v for k, v in vals.items() if v}

        if partner:
            partner.write(vals)
        elif vals.get('name'):
            partner = Partner.create(vals)
        return partner

    @api.model
    def _create_from_check_result(self, result):
        """Cree une prealerte a partir d'un element 'results' de l'endpoint
        de check du backoffice (structure imbriquee preAlert/suite/customer).

        Ne cree rien si aucune preAlert n'est presente ou si le tracking
        existe deja.
        """
        tracking = result.get('trackingNumber')
        pre_alert = result.get('preAlert') or {}
        if not tracking or not pre_alert:
            return self.browse()

        suite = (result.get('suite') or {}).get('suiteNumber')

        # Tracking Odoo correspondant + remplissage de la suite si vide.
        track_rec = self.env['skybox.tracking'].search(
            [('tracking_number', '=ilike', tracking)], limit=1,
        )
        if suite and track_rec and not track_rec.suite_number:
            track_rec.suite_number = suite

        # Client : trouve/cree/mets a jour le partenaire.
        partner = self._find_or_create_partner(result.get('customer') or {})

        # Anti-doublon.
        existing = self.search(
            [('tracking_number', '=ilike', tracking)], limit=1,
        )
        if existing:
            if track_rec and not existing.tracking_id:
                existing.tracking_id = track_rec
            if partner and not existing.partner_id:
                existing.partner_id = partner
            return existing

        # Devise.
        currency = self.env.company.currency_id
        if pre_alert.get('currency'):
            found = self.env['res.currency'].with_context(
                active_test=False,
            ).search([('name', '=', pre_alert['currency'])], limit=1)
            if found:
                currency = found

        # Transporteur (cree si absent).
        courier_id = False
        if pre_alert.get('courier'):
            Courier = self.env['skybox.courier']
            courier = Courier.search(
                [('name', '=ilike', pre_alert['courier'])], limit=1,
            )
            if not courier:
                courier = Courier.create({'name': pre_alert['courier']})
            courier_id = courier.id

        # Articles.
        line_vals = [(0, 0, {
            'description': item.get('description') or '/',
            'quantity': item.get('quantity') or 0.0,
            'unit_value': item.get('unitValue') or 0.0,
            'hs_code': item.get('hsCode'),
            'fragile': bool(item.get('fragile')),
        }) for item in (pre_alert.get('items') or [])]

        # Notes : skybill, statut, client.
        customer = result.get('customer') or {}
        note_lines = []
        if result.get('skybillNumber'):
            note_lines.append("Skybill: %s" % result['skybillNumber'])
        if result.get('status'):
            note_lines.append("Statut backoffice: %s" % result['status'])
        if result.get('message'):
            note_lines.append("Message: %s" % result['message'])
        if customer:
            full_name = ("%s %s" % (customer.get('firstName') or '',
                                    customer.get('lastName') or '')).strip()
            if full_name:
                note_lines.append("Client: %s" % full_name)
            if customer.get('email'):
                note_lines.append("Email: %s" % customer['email'])
            if customer.get('phone'):
                note_lines.append("Tel: %s" % customer['phone'])

        # Date de reception = date de creation du tracking dans Odoo.
        matched_date = False
        if track_rec and track_rec.create_date:
            matched_date = track_rec.create_date.date()

        return self.create({
            'tracking_number': tracking,
            'suite_number': suite,
            'tracking_id': track_rec.id if track_rec else False,
            'partner_id': partner.id if partner else False,
            'courier_id': courier_id,
            'skybill': result.get('skybillNumber'),
            'matched_package_ref': result.get('skybillNumber'),
            'matched_date': matched_date,
            'declared_value': pre_alert.get('declaredValue') or 0.0,
            'currency_id': currency.id,
            'notes': "\n".join(note_lines),
            'line_ids': line_vals,
        })

    @api.depends('line_ids.subtotal')
    def _compute_line_total(self):
        for rec in self:
            rec.line_total = sum(rec.line_ids.mapped('subtotal'))

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('name') or vals['name'] == "New":
                vals['name'] = self.env['ir.sequence'].next_by_code(
                    'skybox.prealerte') or "New"
        records = super().create(vals_list)
        records._fill_reception_date()
        return records

    def _fill_reception_date(self):
        """Date de reception = date de creation du colis recu dans Odoo
        (reception entrante du meme numero de tracking)."""
        Picking = self.env['stock.picking'].sudo()
        for rec in self.filtered('tracking_number'):
            picking = Picking.search([
                ('picking_type_code', '=', 'incoming'),
                ('tracking_number', '=ilike', rec.tracking_number),
                ('state', '!=', 'cancel'),
            ], order='create_date asc', limit=1)
            if not picking:
                continue
            date = fields.Date.context_today(rec, timestamp=picking.create_date)
            if rec.matched_date != date:
                rec.matched_date = date

    # ------------------------------------------------------------------
    # DEMO : simulation du traitement Skybox (PARCEL_PROCESSED)
    # ------------------------------------------------------------------
    def _demo_parcel_envelope(self):
        """Enveloppe PARCEL_PROCESSED (contrat v2) realiste pour la
        prealerte, avec des donnees de demonstration (skybill, mesures,
        client, articles)."""
        self.ensure_one()
        import random
        import uuid
        from .skybox_event import format_skybox_datetime

        env = self.env
        now = fields.Datetime.now()
        iso_now = format_skybox_datetime(env, now)
        picking = env['stock.picking'].search([
            ('picking_type_code', '=', 'incoming'),
            ('tracking_number', '=ilike', self.tracking_number),
            ('state', '!=', 'cancel'),
        ], limit=1)

        # Entrepot : doit etre connu d'Odoo si des codes Skybox existent.
        Warehouse = env['stock.warehouse']
        warehouse_code = (
            picking.picking_type_id.warehouse_id.skybox_code
            or env['ir.config_parameter'].sudo().get_param('skybox.warehouse_code')
            or Warehouse.search([('skybox_code', '!=', False)], limit=1).skybox_code
            or picking.picking_type_id.warehouse_id.code
            or 'DEMO')

        # Bag source : seulement s'il existe et n'est pas ouvert (sinon
        # l'evenement serait rejete BAG_STILL_OPEN).
        bag = picking.bag or self.bag_id
        source_bag = bag.name if bag and bag.skybox_open_state != 'open' else None

        # Client : celui de la prealerte, sinon un client de demo.
        suite = self.suite_number or picking.suite_number or \
            "SKY%05d" % random.randint(10000, 99999)
        partner = self.partner_id or picking.client_id
        if partner:
            names = (partner.name or '').split(' ', 1)
            customer = {
                'customerId': partner.ref or "DEMO-%s" % suite,
                'firstName': names[0],
                'lastName': names[1] if len(names) > 1 else '',
                'email': partner.email or "%s@demo.skybox.test" % suite.lower(),
                'phone': partner.phone or "+212600000000",
            }
        else:
            customer = {
                'customerId': "DEMO-%s" % suite,
                'firstName': "Client",
                'lastName': "Demo %s" % suite,
                'email': "%s@demo.skybox.test" % suite.lower(),
                'phone': "+2126%08d" % random.randint(0, 99999999),
            }

        # Mesures (diviseur 5000 cm3/kg).
        length = random.randint(15, 60)
        width = random.randint(10, 40)
        height = random.randint(5, 30)
        weight = round(random.uniform(0.3, 8.0), 2)
        volumetric = round(length * width * height / 5000.0, 3)
        chargeable = max(weight, volumetric)

        currency = self.currency_id.name or 'USD'
        items = [{
            'lineNo': i,
            'description': line.description,
            'quantity': line.quantity or 1,
            'unitValue': line.unit_value or round(random.uniform(10, 150), 2),
            'currency': currency,
            'hsCode': line.hs_code or None,
            'category': line.category or 'other',
            'fragile': line.fragile,
        } for i, line in enumerate(self.line_ids, start=1)] or [{
            'lineNo': 1,
            'description': "Article demo",
            'quantity': 1,
            'unitValue': round(random.uniform(10, 150), 2),
            'currency': currency,
            'category': 'other',
            'fragile': False,
        }]
        declared = sum(i['quantity'] * i['unitValue'] for i in items)
        skybill_number = "SKB%s%04d" % (now.strftime('%y%m%d'),
                                        random.randint(0, 9999))

        parcel = {
            'trackingNumber': self.tracking_number,
            'revision': 1,
            'result': 'PROCESSED',
            'expectedInBag': bool(source_bag),
            'identification': 'TRACKING',
            'shipmentStatus': 'READY_TO_SHIP',
            'reception': {
                'batchId': "ODOO-DEMO-%s" % now.strftime('%Y%m%d-%H%M%S'),
                'sourceBagCode': source_bag,
                'partnerReceivedAt': format_skybox_datetime(
                    env, picking.create_date or now),
                'receptionOutcome': 'RECEIVED',
                'suiteNumberSentAtReception': suite,
            },
            'processing': {
                'sessionId': "DEMO-SESSION-%s" % now.strftime('%H%M%S'),
                'processedAt': iso_now,
                'processedBy': "demo.operator",
                'packageCondition': 'GOOD',
                'notes': "Traitement de demonstration genere par Odoo.",
            },
            'ownership': {
                'confirmed': True,
                'source': 'PREALERT',
                'suiteNumber': suite,
                'customer': customer,
            },
            'measurements': {
                'actualWeightKg': weight,
                'lengthCm': length,
                'widthCm': width,
                'heightCm': height,
                'volumetricWeightKg': volumetric,
                'chargeableWeightKg': chargeable,
                'volumetricDivisorCm3PerKg': 5000,
            },
            'skybill': {
                'skybillNumber': skybill_number,
                'status': 'CREATED',
                'createdAt': iso_now,
                'total': round(chargeable * 9.5 + 5, 2),
                'currency': currency,
            },
            'preAlert': {
                'preAlertId': self.name,
                'status': 'MATCHED',
                'courier': self.courier_id.name or picking.courier_id.name
                or 'DHL',
                'declaredValue': self.declared_value or declared,
                'currency': currency,
            },
            'itemsSource': 'PREALERT',
            'items': items,
        }
        return {
            'eventId': str(uuid.uuid4()),
            'eventType': 'PARCEL_PROCESSED',
            'contractVersion': 2,
            'occurredAt': iso_now,
            'enqueuedAt': iso_now,
            'sentAt': iso_now,
            'attempt': 1,
            'data': {
                'warehouseCode': warehouse_code,
                'parcel': parcel,
            },
        }

    def action_demo_process(self):
        """Bouton DEMO : simule l'evenement Skybox PARCEL_PROCESSED pour
        chaque prealerte (passe par le meme traitement qu'un vrai callback)."""
        Event = self.env['skybox.event'].sudo()
        errors = []
        for rec in self.filtered('tracking_number'):
            if not rec.declared_value and rec.line_ids:
                rec.declared_value = rec.line_total
            envelope = rec._demo_parcel_envelope()
            code, ack = Event._receive(envelope, {})
            if ack.get('status') not in ('ACCEPTED', 'DUPLICATE'):
                errors.append("%s : %s %s" % (
                    rec.tracking_number, ack.get('reasonCode') or code,
                    ack.get('message') or ''))
            else:
                if not rec.declared_value:
                    rec.declared_value = envelope['data']['parcel'][
                        'preAlert']['declaredValue']
                rec.message_post(body="Traitement Shiplik de demonstration : "
                                      "skybill %s." % rec.skybill)
        if errors:
            raise UserError(_("Simulation refused: %s") % "\n".join(errors))
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': "Traitement demo",
                'message': "%s colis traite(s) (skybill cree)." % len(self),
                'type': 'success',
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    @api.model
    def _skybox_init_reception_dates(self):
        """Remplit la date de reception des prealertes existantes."""
        self.search([('tracking_number', '!=', False)])._fill_reception_date()



class SkyboxPrealerteLine(models.Model):
    _name = 'skybox.prealerte.line'
    _description = "Declared item"

    prealerte_id = fields.Many2one(
        comodel_name='skybox.prealerte', string="Pre-alert",
        required=True, ondelete='cascade',
    )
    currency_id = fields.Many2one(
        related='prealerte_id.currency_id', string="Currency", store=True,
    )
    description = fields.Char(string="Description", required=True)
    quantity = fields.Float(string="Quantity", default=1.0)
    unit_value = fields.Monetary(
        string="Unit value", currency_field='currency_id',
    )
    subtotal = fields.Monetary(
        string="Subtotal", currency_field='currency_id',
        compute='_compute_subtotal', store=True,
    )
    hs_code = fields.Char(string="HS code")
    category = fields.Selection(
        selection=[
            ('electronics', "Electronics"),
            ('clothing', "Clothes"),
            ('documents', "Documents"),
            ('cosmetics', "Cosmetics"),
            ('food', "Food"),
            ('other', "Other"),
        ],
        string="Category",
    )
    fragile = fields.Boolean(string="Fragile flag")
    notes = fields.Char(string="Notes")

    @api.depends('quantity', 'unit_value')
    def _compute_subtotal(self):
        for line in self:
            line.subtotal = line.quantity * line.unit_value
