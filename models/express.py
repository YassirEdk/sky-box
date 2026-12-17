# -*- coding: utf-8 -*-
"""Transporteur Express (MedActis Express) : creation des expeditions.

Une expedition Express par colis (carton physique) : un ordre de
consolidation a 2 colis part en 2 cartons, donc 2 expeditions et
2 etiquettes. Chaque expedition est gardee sur la ligne du colis
(skybox.preparation.order.line) :
    POST {URL Express}/shipments/create   (en-tete X-API-KEY)
    POST {URL Express}/shipments/label

Le packer scanne un colis (ou clique Packed dans Odoo) : son expedition est
creee et son etiquette imprimee. L'ordre ne passe en Packed que quand tous
ses colis ont un numero de suivi Express ; si Express refuse, l'ordre ne
change pas d'etat et l'erreur est affichee. Les numeros de suivi de l'ordre
(tous ses colis, separes par une virgule) pre-remplissent le transporteur
de l'expedition envoye a Skybox.

Skybill envoye a Express (pkgSn, unique chez Express) : celui de l'ordre
s'il n'a qu'un colis ; sinon le Skybill propre du colis, ou a defaut
<Skybill de l'ordre>-<n> (n = rang du colis dans l'ordre).
"""
import base64
import io
import json
import logging
from datetime import timedelta

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from .print_job import REPRINT_DELAY_SECONDS

_logger = logging.getLogger(__name__)

EXPRESS_PARAM = 'skybox.express_%s'
DEFAULT_EXPRESS_URL = 'https://medactisexpress.com/api-express'
DEFAULT_CURRENCY = 'MAD'
EXPRESS_CARRIER = 'Express'
EXPRESS_TIMEOUT = 30
# Champs obligatoires pour Express : (cle du payload, libelle pour l'erreur).
REQUIRED_FIELDS = [
    ('pkgSn', "Skybill"),
    ('consigneeName', "Recipient name"),
    ('consigneePhoneNumber', "Recipient phone"),
    ('consigneeAddress1', "Recipient address"),
    ('consigneeCity', "Recipient city"),
    ('consigneeState', "Recipient region"),
    ('consigneeCountry', "Recipient country"),
    ('consigneePostCode', "Recipient postal code"),
    ('senderName', "Sender name (Settings)"),
    ('senderPhoneNumber', "Sender phone (Settings)"),
    ('senderAddress', "Sender address (Settings)"),
    ('senderCity', "Sender city (Settings)"),
    ('senderState', "Sender region (Settings)"),
    ('senderCountry', "Sender country (Settings)"),
    ('senderPostCode', "Sender postal code (Settings)"),
]


def _post_code(value):
    """Express attend un entier ; on garde le texte s'il n'est pas numerique
    (ou s'il commence par 0, pour ne pas perdre le zero)."""
    value = (value or '').strip()
    if value.isdigit() and not value.startswith('0'):
        return int(value)
    return value or False


def _express_param(env, name, default=False):
    return (env['ir.config_parameter'].sudo().get_param(EXPRESS_PARAM % name)
            or default)


def _express_result(data, pkg_sn):
    """Resultat de notre expedition dans la reponse Express (objet seul,
    liste, ou liste sous "shipments" / "results" / "data")."""
    # Reponse reelle : {"status": 201, "data": {"total", "created",
    #                   "shipments": [{"pkgSn", "trackingNumber", "creationStatus"}]}}
    if isinstance(data, dict) and isinstance(data.get('data'), dict):
        data = data['data']
    items = data
    if isinstance(data, dict):
        items = next((data[k] for k in ('shipments', 'results', 'data')
                      if isinstance(data.get(k), list)), [data])
    if not isinstance(items, list):
        return {}
    items = [i for i in items if isinstance(i, dict)]
    return next((i for i in items if str(i.get('pkgSn')) == str(pkg_sn)),
                items[0] if items else {})


def _express_post_shipment(env, shipment):
    """POST {URL Express}/shipments/create d'une expedition deja validee.
    Retourne un dict : ok, tracking, request_body, response_body, message."""
    api_key = _express_param(env, 'api_key')
    url = _express_param(env, 'url', DEFAULT_EXPRESS_URL).rstrip('/') + '/shipments/create'
    shipment = {k: v for k, v in shipment.items()
                if v is not False and v is not None and v != ''}
    body = {'shipments': [shipment]}
    request_body = json.dumps(body, indent=2, ensure_ascii=False)
    try:
        resp = requests.post(url, json=body, timeout=EXPRESS_TIMEOUT,
                             headers={'Content-Type': 'application/json', 'X-API-KEY': api_key})
    except requests.RequestException as e:
        _logger.warning("Express %s : %s", shipment.get('pkgSn'), e)
        return {'ok': False, 'request_body': request_body, 'response_body': None,
                'message': "Express injoignable : %s" % e}
    response_body = resp.text[:20000]
    try:
        data = resp.json()
    except ValueError:
        data = {}
    result = _express_result(data, shipment['pkgSn'])
    tracking = result.get('trackingNumber')
    if resp.ok and tracking and result.get('creationStatus') is not False:
        return {'ok': True, 'tracking': str(tracking), 'request_body': request_body,
                'response_body': response_body}
    message = (result.get('message') or result.get('error')
               or (data.get('message') if isinstance(data, dict) else None)
               or (data.get('error') if isinstance(data, dict) else None)
               or resp.text[:300] or resp.reason)
    if resp.status_code == 409:
        message = "Skybill %s deja cree chez Express (%s)" % (shipment['pkgSn'], message)
    elif resp.status_code in (401, 403):
        message = "Cle API Express refusee (HTTP %s) : %s" % (resp.status_code, message)
    else:
        message = "HTTP %s : %s" % (resp.status_code, message)
    return {'ok': False, 'request_body': request_body, 'response_body': response_body,
            'message': message}


def _express_check_shipment(shipment, who=''):
    """Message d'erreur si l'expedition ne peut pas partir, sinon None."""
    missing = [label for key, label in REQUIRED_FIELDS if not shipment.get(key)]
    if missing:
        return "Champs manquants : %s" % ", ".join(missing)
    if len(str(shipment['pkgSn'])) > 50:
        return "Skybill trop long pour Express (50 caracteres max)."
    if not shipment.get('totalPrice') or shipment['totalPrice'] <= 0:
        # Express refuse un prix nul ("totalPrice: must be greater than 0").
        return ("Valeur du colis %s manquante (prix des produits ou valeur "
                "declaree du colis) : Express refuse un prix a 0." % who)
    return None


def _express_get_label(env, reference):
    """POST {URL Express}/shipments/label -> (pdfBase64, None) ou (None, message)."""
    api_key = _express_param(env, 'api_key')
    url = _express_param(env, 'url', DEFAULT_EXPRESS_URL).rstrip('/') + '/shipments/label'
    try:
        resp = requests.post(url, json={'reference': reference}, timeout=EXPRESS_TIMEOUT,
                             headers={'Content-Type': 'application/json', 'X-API-KEY': api_key or ''})
        data = resp.json()
    except (requests.RequestException, ValueError) as e:
        _logger.warning("Etiquette Express %s : %s", reference, e)
        return None, "Expedition %s creee, etiquette non recue : %s" % (reference, e)
    result = data.get('data') if isinstance(data, dict) and isinstance(data.get('data'), dict) else data
    pdf = result.get('pdfBase64') if isinstance(result, dict) else None
    if not resp.ok or not pdf:
        message = (isinstance(data, dict) and data.get('message')) or resp.text[:300]
        return None, "Expedition %s creee, etiquette non recue (HTTP %s) : %s" % (
            reference, resp.status_code, message)
    return pdf, None


def _pdf_page(pdf_b64, index, expected_pages):
    """Page `index` (0 = premiere) d'un PDF base64, en base64 ; None si le PDF
    n'a pas `expected_pages` pages (on garde alors le PDF entier)."""
    try:
        from odoo.tools.pdf import PdfFileReader, PdfFileWriter
        data = base64.b64decode(pdf_b64)
        reader = PdfFileReader(io.BytesIO(data), strict=False)
        count = len(reader.pages) if hasattr(reader, 'pages') else reader.getNumPages()
        if count != expected_pages or not (0 <= index < count):
            return None
        page = reader.pages[index] if hasattr(reader, 'pages') else reader.getPage(index)
        writer = PdfFileWriter()
        (writer.add_page if hasattr(writer, 'add_page') else writer.addPage)(page)
        out = io.BytesIO()
        writer.write(out)
        return base64.b64encode(out.getvalue())
    except Exception:  # noqa: BLE001
        _logger.exception("Etiquette Express : decoupage du PDF impossible")
        return None


class SkyboxExpressLog(models.Model):
    """Expeditions creees chez Express, enregistrees tout de suite dans une
    transaction a part (jamais annulee avec la requete).

    L'appel Express a lieu au milieu de la requete Odoo : si la requete est
    ensuite annulee (erreur plus loin, ou conflit de serialisation -> Odoo la
    rejoue), le numero de suivi ecrit sur le colis est perdu alors que
    l'expedition existe chez Express ; le renvoi du meme Skybill est refuse
    (409) et le colis reste bloque. Avant tout appel, _send_express reprend
    donc le suivi deja obtenu pour ce colis."""
    _name = 'skybox.express.log'
    _description = "Express shipment created (log)"
    _order = 'id desc'
    _log_access = False

    line_id = fields.Integer(string="Parcel (id)", index=True, readonly=True)
    pkg_sn = fields.Char(string="Skybill", index=True, readonly=True)
    tracking_number = fields.Char(string="Express tracking", readonly=True)
    request_body = fields.Text(string="JSON sent", readonly=True)
    response_body = fields.Text(string="JSON received", readonly=True)
    logged_at = fields.Datetime(string="On", readonly=True)

    @api.model
    def _get(self, line_id):
        """(suivi, requete, reponse) deja obtenu pour ce colis, ou None.
        Lu dans un curseur a part : voit aussi ce qu'une requete annulee a
        enregistre."""
        with self.env.registry.cursor() as cr:
            cr.execute("""SELECT tracking_number, request_body, response_body
                            FROM skybox_express_log
                           WHERE line_id = %s AND tracking_number IS NOT NULL
                        ORDER BY id DESC LIMIT 1""", [line_id])
            return cr.fetchone()

    @api.model
    def _add(self, line_id, pkg_sn, tracking, request_body, response_body):
        """Enregistre et valide (commit) immediatement l'expedition creee."""
        try:
            with self.env.registry.cursor() as cr:
                cr.execute("""INSERT INTO skybox_express_log
                                (line_id, pkg_sn, tracking_number, request_body,
                                 response_body, logged_at)
                              VALUES (%s, %s, %s, %s, %s, %s)""",
                           [line_id, str(pkg_sn), tracking, request_body,
                            response_body, fields.Datetime.now()])
        except Exception:  # noqa: BLE001
            _logger.exception("Journal Express : enregistrement impossible "
                              "(colis %s, suivi %s)", line_id, tracking)


class SkyboxExpressShipmentMixin(models.AbstractModel):
    """Champs et appels Express communs a l'ordre (anciennes expeditions,
    un seul carton par ordre) et a la ligne de colis (une expedition par
    colis)."""
    _name = 'skybox.express.shipment.mixin'
    _description = "Express shipment"

    express_state = fields.Selection(
        selection=[('sent', "Sent"), ('error', "Error")],
        string="Express shipment", readonly=True, copy=False)
    express_tracking_number = fields.Char(
        string="Express tracking", readonly=True, copy=False, index=True)
    express_message = fields.Char(string="Express response", readonly=True, copy=False)
    express_date = fields.Datetime(string="Sent to Express on", readonly=True, copy=False)
    express_request = fields.Text(string="JSON sent", readonly=True, copy=False)
    express_response = fields.Text(string="JSON received", readonly=True, copy=False)
    express_label = fields.Binary(string="Express label", attachment=True,
                                  readonly=True, copy=False)
    express_label_filename = fields.Char(string="Label file", copy=False)

    def _express_fail(self, message, request_body=None, response_body=None):
        self.write({
            'express_state': 'error',
            'express_message': message[:500],
            'express_date': fields.Datetime.now(),
            'express_request': request_body,
            'express_response': response_body,
        })
        return False

    def _express_fetch_label(self):
        """POST {URL Express}/shipments/label -> PDF de l'etiquette, garde sur
        l'enregistrement. Reponse : {"status": 201, "data": {"pkgSn",
        "trackingNumber", "pdfBase64", "contentType"}}. Retourne True si
        l'etiquette est la."""
        self.ensure_one()
        if not self.express_tracking_number:
            return False
        pdf, message = _express_get_label(self.env, self.express_tracking_number)
        if not pdf:
            self.express_message = message
            return False
        self.write({
            'express_label': pdf,
            'express_label_filename': 'etiquette_%s.pdf' % self.express_tracking_number,
        })
        return True

    def _express_label_order(self):
        """Ordre de preparation auquel rattacher l'impression."""
        raise NotImplementedError

    def _express_print_name(self):
        """Nom du travail d'impression (sert aussi a l'anti double-scan)."""
        self.ensure_one()
        return "Etiquette %s" % (self.express_tracking_number or self.display_name)

    def _print_label(self, user=None):
        """Met l'etiquette Express dans la file de l'imprimante du packer."""
        self.ensure_one()
        if not self.express_label:
            return False
        user = user or self.env.user
        printer = self.env['skybox.printer'].sudo()._for_user(user)
        if not printer:
            self.express_message = (self.express_message or '') + \
                " | Aucune imprimante configuree."
            return False
        Job = self.env['skybox.print.job'].sudo()
        name = self._express_print_name()
        # Imprimante hors ligne et colis rescanne : l'etiquette attend deja
        # dans la file -> pas de 2e copie (une seule sortira au retour de
        # l'imprimante).
        waiting = Job.search([('printer_id', '=', printer.id), ('name', '=', name),
                              ('state', 'in', ('pending', 'printing'))], limit=1)
        if waiting:
            return waiting
        return Job.create({
            'name': name,
            'printer_id': printer.id,
            'order_id': self._express_label_order().id,
            'pdf': self.express_label,
            'filename': self.express_label_filename,
            'requested_by': user.id,
        })

    def _express_label_ready(self):
        """Etiquette presente (telechargee si besoin)."""
        self.ensure_one()
        return bool(self.express_label) or self._express_fetch_label()


class SkyboxPreparationOrderLine(models.Model):
    """Un colis = un carton = une expedition Express."""
    _name = 'skybox.preparation.order.line'
    _inherit = ['skybox.preparation.order.line', 'skybox.express.shipment.mixin']

    express_tracking_display = fields.Char(
        string="Express tracking", compute='_compute_express_tracking_display',
        help="Express tracking of the parcel (its shipment), or the order's for a legacy single-shipment sending.")

    @api.depends('express_tracking_number', 'order_id.express_tracking_number')
    def _compute_express_tracking_display(self):
        for line in self:
            line.express_tracking_display = (
                line.express_tracking_number
                or (line.order_id.express_tracking_number
                    if not any(line.order_id.line_ids.mapped('express_tracking_number'))
                    else False)
                or False)

    express_piece_label = fields.Char(
        string="Piece", compute='_compute_express_piece',
        help="Parcel rank in the order (1/3, 2/3...): piece of the Express shipment of a consolidation, and page of its label.")

    @api.depends('order_id.line_ids', 'order_id.line_ids.pick_state')
    def _compute_express_piece(self):
        for line in self:
            index, total = line._express_piece()
            line.express_piece_label = "%s/%s" % (index, total) if total else False

    def _express_piece(self):
        """(rang, total) du colis parmi les colis expedies de son ordre."""
        self.ensure_one()
        order = self.order_id
        if not order or order.is_batch or order.is_group:
            return 0, 0
        ids = sorted(order._express_boxes().ids)
        if self.id not in ids:
            return 0, len(ids)
        return ids.index(self.id) + 1, len(ids)

    def _express_print_name(self):
        name = super()._express_print_name()
        if self.order_id._express_consolidated():
            name += " %s" % self.express_piece_label
        return name

    def _express_label_order(self):
        return self.order_id

    def _express_ship_sn(self):
        """Skybill de l'expedition Express (pkgSn) : celui de la commande pour
        une consolidation (une expedition, un colis = une piece), sinon celui
        du colis."""
        self.ensure_one()
        if self.order_id._express_consolidated():
            return self.order_id.skybill_number or self.order_id.name
        return self._express_pkg_sn()

    def _express_pkg_sn(self):
        """Skybill envoye a Express (pkgSn), unique par colis."""
        self.ensure_one()
        order = self.order_id
        boxes = order._express_boxes()
        if len(boxes) <= 1:
            return order.skybill_number or self.skybill_number or self.parcel_id.skybill_number
        own = self.skybill_number or self.parcel_id.skybill_number
        if own and own != order.skybill_number:
            same = boxes.filtered(
                lambda b: (b.skybill_number or b.parcel_id.skybill_number) == own)
            if len(same) == 1:
                return own
        # Rang stable du colis dans l'ordre (meme si un autre colis manque).
        index = sorted(order.line_ids.ids).index(self.id) + 1
        return "%s-%s" % (order.skybill_number or order.name, index)

    def _express_payload(self):
        self.ensure_one()
        order = self.order_id
        param = lambda name, default=False: _express_param(self.env, name, default)  # noqa: E731
        single = len(order._express_boxes()) <= 1
        parcel = self.parcel_id
        items = parcel.line_ids

        total_price = sum(items.mapped('subtotal')) or parcel.declared_value or 0.0
        currency = (items.mapped('currency_id')[:1].name
                    or parcel.declared_currency_id.name
                    or param('currency', DEFAULT_CURRENCY))
        quantity = int(sum(items.mapped('quantity'))) or 1
        weight = (self.weight or parcel.actual_weight
                  or (order.total_weight if single else 0.0))
        descriptions = []
        for desc in items.mapped('description'):
            desc = (desc or '').strip()
            if desc and desc != '/' and desc not in descriptions:
                descriptions.append(desc)
        description = ', '.join(descriptions)[:250] or param('description', 'Colis')

        partner = order.partner_id
        country = order.ship_to_country_id.with_context(lang='en_US')
        # Code carton : saisi par l'agent (app mobile) ; jamais la reference PREP.
        carton = order.package_code if single else self.tracking_number
        # Consolidation : chaque colis a sa propre expedition, mais declare le
        # nombre de colis (Skybills enfants) de la consolidation.
        pieces = 1
        if (order.order_type or '').upper() == 'CONSOLIDATION':
            pieces = max(len(order._express_boxes()), 1)
        return {
            'pkgSn': self._express_pkg_sn() or False,
            'cartonSn': carton or False,
            'consigneeName': order.ship_to_name or partner.name or False,
            'consigneePhoneNumber': order.ship_to_phone or partner.phone or False,
            'consigneeEmail': order.ship_to_email or partner.email or False,
            'consigneeAddress1': order.ship_to_address or False,
            'consigneeAddress2': order.ship_to_address2 or False,
            'consigneeCity': order.ship_to_city or False,
            'consigneeState': order.ship_to_state or False,
            'consigneeCountry': country.name or False,
            'consigneePostCode': _post_code(order.ship_to_zip),
            'senderName': param('sender_name'),
            'senderPhoneNumber': param('sender_phone'),
            'senderEmail': param('sender_email'),
            'senderAddress': param('sender_address'),
            'senderCity': param('sender_city'),
            'senderState': param('sender_state'),
            'senderCountry': param('sender_country'),
            'senderPostCode': _post_code(param('sender_zip')),
            'totalPrice': round(total_price, 2),
            'totalWeight': round(weight, 3),
            'quantity': quantity,
            'numberOfPieces': pieces,
            'currency': currency,
            'description': description,
        }

    def _send_express(self):
        """Cree l'expedition du colis chez Express. Retourne True si Express a
        renvoye un numero de suivi. Deja envoye : ne renvoie pas (pas de
        doublon)."""
        self.ensure_one()
        if self.express_tracking_number:
            return True
        if self.order_id._express_consolidated():
            # Consolidation : une seule expedition (Skybill de la commande),
            # chaque colis en est une piece avec le meme suivi.
            return self.order_id._express_send_consolidated(self)
        # Expedition deja creee par une requete annulee / rejouee : on reprend
        # son suivi au lieu de renvoyer le meme Skybill (409 chez Express).
        known = self.env['skybox.express.log']._get(self.id)
        if known:
            tracking, request_body, response_body = known
            self.write({
                'express_state': 'sent',
                'express_tracking_number': tracking,
                'express_message': "Expedition creee : %s" % tracking,
                'express_date': fields.Datetime.now(),
                'express_request': request_body,
                'express_response': response_body,
            })
            return True
        if not _express_param(self.env, 'api_key'):
            return self._express_fail(
                "Cle API Express manquante (Parametres > Transporteur Express).")
        shipment = self._express_payload()
        error = _express_check_shipment(shipment, self.tracking_number or '')
        if error:
            return self._express_fail(error)
        res = _express_post_shipment(self.env, shipment)
        if not res['ok']:
            return self._express_fail(res['message'], res['request_body'], res['response_body'])
        self.env['skybox.express.log']._add(
            self.id, shipment['pkgSn'], res['tracking'], res['request_body'], res['response_body'])
        self.write({
            'express_state': 'sent',
            'express_tracking_number': res['tracking'],
            'express_message': "Expedition creee : %s" % res['tracking'],
            'express_date': fields.Datetime.now(),
            'express_request': res['request_body'],
            'express_response': res['response_body'],
        })
        return True

    def _express_fetch_label(self):
        """Consolidation : l'etiquette de l'expedition (une page par piece)
        est telechargee une fois ; chaque colis garde SA page (1/3, 2/3...)."""
        self.ensure_one()
        order = self.order_id
        if not (self.express_tracking_number and order._express_consolidated()):
            return super()._express_fetch_label()
        if not order.express_shared_label:
            pdf, message = _express_get_label(self.env, self.express_tracking_number)
            if not pdf:
                self.express_message = message
                return False
            order.sudo().express_shared_label = pdf
        index, total = self._express_piece()
        page = _pdf_page(order.express_shared_label, index - 1, total)
        if page is None:
            _logger.warning("Etiquette Express %s : %s page(s) attendue(s), PDF entier "
                            "garde pour le colis %s", self.express_tracking_number,
                            total, self.tracking_number)
        self.write({
            'express_label': page or order.express_shared_label,
            'express_label_filename': 'etiquette_%s_%s-%s.pdf' % (
                self.express_tracking_number, index, total),
        })
        return True

    def _express_box_info(self):
        """Colis dans la reponse de l'app (/skybox/api/pack)."""
        self.ensure_one()
        label = self.express_label
        return {
            'parcel': self.tracking_number or None,
            'skybill': self._express_pkg_sn() or None,
            'piece': self.express_piece_label or None,
            'state': self.express_state or None,
            'tracking_number': self.express_tracking_number or None,
            'message': self.express_message or None,
            'label_filename': self.express_label_filename or None,
            'label_pdf_base64': (label.decode() if isinstance(label, bytes)
                                 else label) or None,
        }


class SkyboxPreparationOrder(models.Model):
    _name = 'skybox.preparation.order'
    _inherit = ['skybox.preparation.order', 'skybox.express.shipment.mixin']

    # Adresse de livraison : complements demandes par Express.
    ship_to_email = fields.Char(string="Email")
    ship_to_address2 = fields.Char(string="Address line 2")
    ship_to_state = fields.Char(string="Region")
    ship_to_zip = fields.Char(string="Postal code")

    # Resume des expeditions des colis (suivi de chaque colis, separes par
    # une virgule). Sur les anciens ordres : l'expedition unique de l'ordre.
    express_state = fields.Selection(tracking=True)
    express_tracking_number = fields.Char(tracking=True)
    express_pending = fields.Boolean(
        string="Parcels to send to Express", compute='_compute_express_pending',
        help="At least one parcel of the order has no Express shipment yet.")

    # Consolidation : une seule expedition Express (Skybill de la commande),
    # chaque colis en est une piece (meme suivi, sa propre page d'etiquette).
    express_shared_tracking = fields.Char(string="Express tracking (consolidation)",
                                          readonly=True, copy=False, index=True)
    express_shared_label = fields.Binary(string="Express label (all pieces)",
                                         attachment=True, readonly=True, copy=False)

    express_legacy_multi = fields.Boolean(
        string="One label for several parcels",
        compute='_compute_express_pending',
        help="Legacy Express shipment: one shipment for several parcels. Not allowed (one label per parcel): cancel it at Express, then resend per parcel.")

    @api.depends('express_tracking_number', 'line_ids.express_tracking_number',
                 'line_ids.pick_state', 'is_batch', 'is_group')
    def _compute_express_pending(self):
        for order in self:
            order.express_pending = bool(order._express_pending_boxes())
            order.express_legacy_multi = order._express_legacy_multi()

    def _express_legacy_multi(self):
        """Ancien envoi en une seule expedition alors que l'ordre a plusieurs
        colis : son etiquette couvre plusieurs colis, elle ne doit jamais
        etre imprimee."""
        self.ensure_one()
        return self._express_legacy_sent() and len(self._express_boxes()) > 1

    def _express_check_one_label_per_parcel(self):
        """Une etiquette = un colis : refuse d'imprimer l'etiquette unique
        d'un ancien envoi qui couvre plusieurs colis."""
        for order in self.filtered(lambda o: o._express_legacy_multi()):
            raise UserError(
                _("Order %s was sent to Express as ONE single shipment (%s) for %s parcels: its label covers several parcels and cannot be printed (one label per parcel). Cancel this shipment at Express, then click \"Resend to Express per parcel\" on the order.")
                % (order.name, order.express_tracking_number,
                   len(order._express_boxes())))

    def action_express_redo_per_parcel(self):
        """Ancien envoi unique pour plusieurs colis (deja annule chez Express) :
        efface cette expedition pour que chaque colis soit envoye avec son
        propre Skybill et sa propre etiquette (Envoyer a Express, ou scan du
        packer)."""
        if not (self.env.user.has_group('skybox_custom.group_skybox_manager')
                or self.env.user.has_group('skybox_custom.group_skybox_admin')):
            raise UserError(_("Reserved to Shiplik managers / administrators."))
        for order in self.filtered(lambda o: o._express_legacy_multi()):
            old = order.express_tracking_number
            vals = {
                'express_state': False, 'express_tracking_number': False,
                'express_message': False, 'express_date': False,
                'express_request': False, 'express_response': False,
                'express_label': False, 'express_label_filename': False,
            }
            if order.carrier == EXPRESS_CARRIER and order.carrier_tracking_number == old:
                vals.update(carrier=False, carrier_tracking_number=False)
            order.write(vals)
            order.message_post(body=(
                "Ancienne expedition Express %s (une seule pour %s colis) "
                "effacee par %s : chaque colis sera envoye avec sa propre "
                "etiquette. Verifier qu'elle est annulee chez Express."
                % (old, len(order._express_boxes()), self.env.user.name)))
        return True

    def _express_label_order(self):
        return self

    # ------------------------------------------------------------------
    # Colis (cartons) de l'ordre
    # ------------------------------------------------------------------
    @api.model
    def _express_param(self, name, default=False):
        return _express_param(self.env, name, default)

    # Une expedition par consolidation (Skybill parent, une piece par colis) :
    # desactive - Express ne renvoie qu'UNE etiquette pour toutes les pieces.
    # Chaque colis a donc sa propre expedition, son suivi et son etiquette.
    EXPRESS_ONE_SHIPMENT_PER_CONSOLIDATION = False

    def _express_consolidated(self):
        """Commande de consolidation a plusieurs colis : une seule expedition
        Express, une piece par colis (nouveaux envois seulement). Inactif
        tant que EXPRESS_ONE_SHIPMENT_PER_CONSOLIDATION est faux."""
        self.ensure_one()
        if not self.EXPRESS_ONE_SHIPMENT_PER_CONSOLIDATION:
            return False
        if self.is_batch or self.is_group:
            return False
        if (self.order_type or '').upper() != 'CONSOLIDATION':
            return False
        boxes = self._express_boxes()
        if len(boxes) <= 1:
            return False
        # Deja expedie colis par colis (avant cette regle) : on ne change pas.
        sent = boxes.filtered('express_tracking_number')
        if sent and not self.express_shared_tracking and len(set(sent.mapped('express_tracking_number'))) > 1:
            return False
        return True

    def _express_consolidated_payload(self):
        """Expedition de la consolidation : Skybill de la commande, une piece
        par colis, totaux (poids, valeur, quantite) de tous les colis."""
        self.ensure_one()
        boxes = self._express_boxes()
        payloads = [b._express_payload() for b in boxes]
        shipment = dict(payloads[0])
        descriptions = []
        for p in payloads:
            for desc in (p.get('description') or '').split(', '):
                if desc and desc not in descriptions:
                    descriptions.append(desc)
        shipment.update({
            'pkgSn': self.skybill_number or self.name,
            'cartonSn': self.package_code or False,
            'numberOfPieces': len(boxes),
            'totalPrice': round(sum(p.get('totalPrice') or 0 for p in payloads), 2),
            'totalWeight': round(sum(p.get('totalWeight') or 0 for p in payloads), 3),
            'quantity': sum(p.get('quantity') or 0 for p in payloads) or len(boxes),
            'description': ', '.join(descriptions)[:250] or shipment.get('description'),
        })
        return shipment

    def _express_send_consolidated(self, line):
        """Pose sur `line` le suivi de l'expedition de la consolidation ; la
        cree chez Express au premier colis scanne. Retourne True si le colis
        a son suivi."""
        self.ensure_one()
        Log = self.env['skybox.express.log']
        order = self.sudo()
        if not order.express_shared_tracking:
            # Expedition deja creee par une requete annulee / rejouee.
            known = Log._get(-order.id)
            if known:
                order.express_shared_tracking = known[0]
            else:
                if not _express_param(self.env, 'api_key'):
                    return line._express_fail(
                        "Cle API Express manquante (Parametres > Transporteur Express).")
                shipment = order._express_consolidated_payload()
                error = _express_check_shipment(shipment, order.name)
                if error:
                    return line._express_fail(error)
                res = _express_post_shipment(self.env, shipment)
                if not res['ok']:
                    return line._express_fail(res['message'], res['request_body'],
                                              res['response_body'])
                # Journal a part (cle = -id de l'ordre) : jamais perdu.
                Log._add(-order.id, shipment['pkgSn'], res['tracking'],
                         res['request_body'], res['response_body'])
                order.write({'express_shared_tracking': res['tracking'],
                             'express_shared_label': False})
                order.message_post(body="Expedition Express %s creee pour la consolidation "
                                        "(%s pieces, Skybill %s)." % (
                                            res['tracking'], shipment['numberOfPieces'],
                                            shipment['pkgSn']))
                line_vals = {'express_request': res['request_body'],
                             'express_response': res['response_body']}
                line.write(line_vals)
        line.write({
            'express_state': 'sent',
            'express_tracking_number': order.express_shared_tracking,
            'express_message': "Expedition creee : %s (piece %s)" % (
                order.express_shared_tracking, line.express_piece_label),
            'express_date': fields.Datetime.now(),
        })
        return True

    def _express_boxes(self):
        """Colis qui partent chez Express : un carton par colis, sans les
        colis manquants. Rien pour un batch ou une commande groupee."""
        self.ensure_one()
        if self.is_batch or self.is_group:
            return self.env['skybox.preparation.order.line']
        return self.line_ids.filtered(lambda l: l.pick_state != 'MISSING')

    def _express_legacy_sent(self):
        """Ancien ordre envoye a Express en un seul carton (suivi sur l'ordre,
        aucun sur ses colis)."""
        self.ensure_one()
        return (bool(self.express_tracking_number)
                and not any(self.line_ids.mapped('express_tracking_number')))

    def _express_pending_boxes(self):
        self.ensure_one()
        if self._express_legacy_sent():
            return self.env['skybox.preparation.order.line']
        return self._express_boxes().filtered(lambda l: not l.express_tracking_number)

    def _express_box_for(self, code):
        """Colis de l'ordre scanne (tracking ou Skybill du colis). Vide si le
        code designe l'ordre lui-meme (Skybill, nom, reference)."""
        self.ensure_one()
        code = (code or '').strip().lower()
        lines = self.env['skybox.preparation.order.line']
        if not code or code in {(v or '').lower() for v in (
                self.skybill_number, self.name, self.reference)}:
            return lines
        return self.line_ids.filtered(lambda l: code in {
            (l.tracking_number or '').lower(), (l.skybill_number or '').lower(),
            (l.parcel_id.skybill_number or '').lower()})[:1]

    def _express_summary(self):
        """Resume sur l'ordre des expeditions de ses colis ; les numeros de
        suivi pre-remplissent l'expedition (Expedie) envoyee a Skybox."""
        for order in self:
            boxes = order._express_boxes()
            if not boxes or order._express_legacy_sent():
                continue
            done = boxes.filtered('express_tracking_number')
            failed = boxes.filtered(
                lambda b: b.express_state == 'error' and not b.express_tracking_number)
            codes = []
            for t in done.mapped('express_tracking_number'):
                if t not in codes:
                    codes.append(t)
            trackings = ", ".join(codes)
            messages = ["%s : %s" % (b.tracking_number or b.id, b.express_message)
                        for b in boxes if b.express_message]
            last = boxes.filtered('express_date').sorted('express_date')[-1:]
            vals = {
                'express_state': 'error' if failed else ('sent' if done else False),
                'express_tracking_number': trackings or False,
                'express_message': " | ".join(messages)[:500] or False,
                'express_date': last.express_date or False,
                'express_request': last.express_request or False,
                'express_response': last.express_response or False,
            }
            if trackings and (not order.carrier_tracking_number
                              or order.carrier == EXPRESS_CARRIER):
                vals.update(carrier=EXPRESS_CARRIER, carrier_tracking_number=trackings)
            order.write(vals)

    # ------------------------------------------------------------------
    # Envoi
    # ------------------------------------------------------------------
    def _send_express(self, boxes=None):
        """Cree chez Express l'expedition des colis `boxes` (defaut : ceux qui
        n'en ont pas encore). Retourne les colis envoyes par cet appel."""
        self.ensure_one()
        Line = self.env['skybox.preparation.order.line']
        if self._express_legacy_sent():
            return Line
        if not self._express_boxes():
            self._express_fail("Aucun colis a envoyer a Express.")
            return Line
        boxes = self._express_pending_boxes() if boxes is None else boxes
        sent = Line
        for box in boxes.filtered(lambda b: not b.express_tracking_number):
            if box._send_express():
                sent |= box
        self._express_summary()
        return sent

    def _express_recently_printed(self, shipment):
        """Etiquette de cette expedition (colis, ou ordre envoye en un seul
        carton) deja envoyee a l'imprimante il y a moins de
        REPRINT_DELAY_SECONDS secondes (double scan)."""
        self.ensure_one()
        if not shipment.express_tracking_number:
            return False
        recent = fields.Datetime.now() - timedelta(seconds=REPRINT_DELAY_SECONDS)
        name = shipment._express_print_name()
        return bool(self.print_job_ids.filtered(
            lambda j: j.name == name and j.create_date >= recent
            and j.state != 'error'))

    def _express_print_boxes(self, boxes, user=None):
        """Etiquette de chaque colis (telechargee si besoin) -> imprimante."""
        for box in boxes.filtered('express_tracking_number'):
            if box._express_label_ready():
                box._print_label(user)

    def action_send_express(self):
        for order in self:
            if order.is_batch:
                raise UserError(_("A batch is not sent to Express: send order %s itself.") % order.name)
            if order.is_group:
                raise UserError(order._express_group_message())
            if order.state not in ('packed', 'ready', 'dispatched'):
                raise UserError(_("Order %s must be Packed before sending to Express.") % order.name)
        self._express_ship_and_print()
        return True

    def _express_ship_and_print(self):
        """Cree les expeditions Express des colis, imprime leurs etiquettes,
        avec une notification du resultat. Un echec Express ne bloque rien :
        le message reste sur l'ordre (bouton Envoyer a Express)."""
        for order in self:
            order._express_print_boxes(order._send_express())
            ok = not order._express_pending_boxes()
            self.env.user._bus_send('simple_notification', {
                'title': "Express" if ok else "Envoi Express",
                'message': "%s : %s" % (order.name, order.express_message or ''),
                'type': 'success' if ok else 'warning',
                'sticky': not ok,
            })

    def action_packed(self):
        """Bouton Packed : l'expedition Express de chaque colis est d'abord
        creee ; l'ordre ne passe en Packed que si tous ses colis ont un numero
        de suivi. Refus Express : l'ordre garde son etat et l'erreur est
        affichee (les colis acceptes gardent leur expedition et leur
        etiquette s'imprime). (Depuis l'app, _express_pack s'en charge
        lui-meme : contexte skybox_no_express_auto.)"""
        if self.env.context.get('skybox_no_express_auto'):
            return super().action_packed()
        self._check_open()
        cartons = self.filtered(
            lambda o: o.state in ('new', 'picking', 'picked')
            and o._express_pending_boxes())
        refused = self.browse()
        for order in cartons:
            order._express_print_boxes(order._send_express())
            if order._express_pending_boxes():
                refused |= order
        res = True
        to_pack = self - refused
        if to_pack:
            res = super(SkyboxPreparationOrder, to_pack).action_packed()
        for order in cartons - refused:
            self.env.user._bus_send('simple_notification', {
                'title': "Express",
                'message': "%s : %s" % (order.name, order.express_message or ''),
                'type': 'success',
                'sticky': False,
            })
        if refused:
            return refused._express_refused_notification()
        return res

    def _express_refused_notification(self):
        """Erreur Express affichee a l'utilisateur ; le formulaire est
        recharge pour montrer la reponse Express sur la fiche."""
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': "Express a refuse l'envoi : ordre non Packed",
                'message': "\n".join("%s : %s" % (o.name, o.express_message or '')
                                     for o in self),
                'type': 'danger',
                'sticky': True,
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    def _express_group_message(self):
        self.ensure_one()
        kids = self.child_ids.filtered(lambda c: c.state != 'cancelled')
        return _("%s is a grouped order: each parcel goes to Express with its "
                 "own Skybill. Scan / pack: %s") % (
            self.name, ", ".join(k.skybill_number or k.name for k in kids))

    # ------------------------------------------------------------------
    # Emballage depuis l'app (packer)
    # ------------------------------------------------------------------
    @api.model
    def _express_find(self, code):
        """Ordre a emballer, par Skybill, nom, reference, ou tracking / Skybill
        d'un de ses colis. Un ordre de commande groupee est renvoye tel quel
        (une etiquette par colis)."""
        code = (code or '').strip()
        if not code:
            return self.browse()
        base = [('is_batch', '=', False), ('state', '!=', 'cancelled')]
        order = self.search(base + [
            '|', '|', ('skybill_number', '=ilike', code),
            ('name', '=ilike', code), ('reference', '=ilike', code)],
            order='id desc', limit=1)
        if not order:
            order = self.search(base + [
                '|', ('line_ids.tracking_number', '=ilike', code),
                ('line_ids.skybill_number', '=ilike', code)],
                order='id desc', limit=1)
        return order

    def _express_pack(self, carton_code=False, code=False):
        """Expedition Express du colis scanne (`code` = tracking ou Skybill du
        colis), ou de tous les colis restants si `code` designe l'ordre ;
        puis Packed quand tous les colis de l'ordre sont envoyes.
        Retourne (ok, colis traites) : ok = Express a accepte ces colis.
        Leve UserError si l'ordre n'est pas pret a emballer."""
        self.ensure_one()
        Line = self.env['skybox.preparation.order.line']
        if self.is_group:
            raise UserError(self._express_group_message())
        self._check_open()
        if self.state in ('new', 'picking'):
            raise UserError(_("Order %s is not picked yet.") % self.name)
        if self._express_legacy_sent():
            # Ancien ordre deja envoye en un seul carton : meme etiquette
            # reimprimee (jamais de nouvelle expedition) - seulement si elle
            # ne couvre qu'un colis.
            self._express_check_one_label_per_parcel()
            if not self._express_recently_printed(self) and self._express_label_ready():
                self._print_label(self.env.user)
            return True, Line
        box = self._express_box_for(code)
        if box and box.pick_state == 'MISSING':
            raise UserError(_("Parcel %s is missing: it is not sent to Express.") % box.tracking_number)
        if not self._express_boxes():
            raise UserError(_("Order %s has no parcel to ship.") % self.name)
        if carton_code and not self.express_tracking_number:
            self.package_code = carton_code
        # Colis scanne ; sinon les colis pas encore envoyes ; tous envoyes :
        # tous les colis (reimpression).
        boxes = (box or self._express_pending_boxes()
                 or self._express_boxes().filtered('express_tracking_number'))
        self._send_express(boxes)
        # Etiquette imprimee sur le poste du packer : nouvelle expedition, ou
        # rescan d'un colis deja envoye (meme etiquette, jamais de nouvelle
        # expedition). Anti double-scan : pas de 2e impression du meme colis
        # dans les REPRINT_DELAY_SECONDS secondes.
        self._express_print_boxes(
            boxes.filtered(lambda b: not self._express_recently_printed(b)),
            self.env.user)
        ok = all(boxes.mapped('express_tracking_number'))
        if ok and self.state == 'picked' and not self._express_pending_boxes():
            # Packed (la commande groupee suit via _sync_from_children).
            self.with_context(skybox_no_express_auto=True).action_packed()
        return ok, boxes
