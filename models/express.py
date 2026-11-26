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
import json
import logging
from datetime import timedelta

import requests

from odoo import api, fields, models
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
    ('consigneeName', "Nom du destinataire"),
    ('consigneePhoneNumber', "Telephone du destinataire"),
    ('consigneeAddress1', "Adresse du destinataire"),
    ('consigneeCity', "Ville du destinataire"),
    ('consigneeState', "Region du destinataire"),
    ('consigneeCountry', "Pays du destinataire"),
    ('consigneePostCode', "Code postal du destinataire"),
    ('senderName', "Nom de l'expediteur (Parametres)"),
    ('senderPhoneNumber', "Telephone de l'expediteur (Parametres)"),
    ('senderAddress', "Adresse de l'expediteur (Parametres)"),
    ('senderCity', "Ville de l'expediteur (Parametres)"),
    ('senderState', "Region de l'expediteur (Parametres)"),
    ('senderCountry', "Pays de l'expediteur (Parametres)"),
    ('senderPostCode', "Code postal de l'expediteur (Parametres)"),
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
    _description = "Expedition Express creee (journal)"
    _order = 'id desc'
    _log_access = False

    line_id = fields.Integer(string="Colis (id)", index=True, readonly=True)
    pkg_sn = fields.Char(string="Skybill", index=True, readonly=True)
    tracking_number = fields.Char(string="Suivi Express", readonly=True)
    request_body = fields.Text(string="JSON envoye", readonly=True)
    response_body = fields.Text(string="JSON recu", readonly=True)
    logged_at = fields.Datetime(string="Le", readonly=True)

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
    _description = "Expedition Express"

    express_state = fields.Selection(
        selection=[('sent', "Envoye"), ('error', "Erreur")],
        string="Envoi Express", readonly=True, copy=False)
    express_tracking_number = fields.Char(
        string="Suivi Express", readonly=True, copy=False, index=True)
    express_message = fields.Char(string="Reponse Express", readonly=True, copy=False)
    express_date = fields.Datetime(string="Envoye a Express le", readonly=True, copy=False)
    express_request = fields.Text(string="JSON envoye", readonly=True, copy=False)
    express_response = fields.Text(string="JSON recu", readonly=True, copy=False)
    express_label = fields.Binary(string="Etiquette Express", attachment=True,
                                  readonly=True, copy=False)
    express_label_filename = fields.Char(string="Fichier etiquette", copy=False)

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
        api_key = _express_param(self.env, 'api_key')
        url = _express_param(self.env, 'url', DEFAULT_EXPRESS_URL).rstrip('/') + '/shipments/label'
        try:
            resp = requests.post(
                url, json={'reference': self.express_tracking_number},
                timeout=EXPRESS_TIMEOUT,
                headers={'Content-Type': 'application/json', 'X-API-KEY': api_key or ''})
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            _logger.warning("Etiquette Express %s : %s", self.display_name, e)
            self.express_message = "Expedition %s creee, etiquette non recue : %s" % (
                self.express_tracking_number, e)
            return False
        result = data.get('data') if isinstance(data, dict) and isinstance(
            data.get('data'), dict) else data
        pdf = result.get('pdfBase64') if isinstance(result, dict) else None
        if not resp.ok or not pdf:
            message = (isinstance(data, dict) and data.get('message')) or resp.text[:300]
            self.express_message = "Expedition %s creee, etiquette non recue (HTTP %s) : %s" % (
                self.express_tracking_number, resp.status_code, message)
            return False
        self.write({
            'express_label': pdf,
            'express_label_filename': 'etiquette_%s.pdf' % self.express_tracking_number,
        })
        return True

    def _express_label_order(self):
        """Ordre de preparation auquel rattacher l'impression."""
        raise NotImplementedError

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
        return self.env['skybox.print.job'].sudo().create({
            'name': "Etiquette %s" % (self.express_tracking_number or self.display_name),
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

    def _express_label_order(self):
        return self.order_id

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
        carton = (order.package_code or order.reference) if single else self.tracking_number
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
            'numberOfPieces': 1,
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
        api_key = _express_param(self.env, 'api_key')
        if not api_key:
            return self._express_fail(
                "Cle API Express manquante (Parametres > Transporteur Express).")
        url = _express_param(self.env, 'url', DEFAULT_EXPRESS_URL).rstrip('/') + '/shipments/create'

        shipment = self._express_payload()
        missing = [label for key, label in REQUIRED_FIELDS if not shipment.get(key)]
        if missing:
            return self._express_fail("Champs manquants : %s" % ", ".join(missing))
        if len(str(shipment['pkgSn'])) > 50:
            return self._express_fail("Skybill trop long pour Express (50 caracteres max).")
        if not shipment.get('totalPrice') or shipment['totalPrice'] <= 0:
            # Express refuse un prix nul ("totalPrice: must be greater than 0").
            return self._express_fail(
                "Valeur du colis %s manquante (prix des produits ou valeur "
                "declaree du colis) : Express refuse un prix a 0."
                % (self.tracking_number or ''))
        # On retire les champs vides, mais pas les nombres a 0 : Express
        # refuse totalPrice absent ("must not be null").
        shipment = {k: v for k, v in shipment.items()
                    if v is not False and v is not None and v != ''}
        body = {'shipments': [shipment]}
        request_body = json.dumps(body, indent=2, ensure_ascii=False)

        try:
            resp = requests.post(
                url, json=body, timeout=EXPRESS_TIMEOUT,
                headers={'Content-Type': 'application/json', 'X-API-KEY': api_key})
        except requests.RequestException as e:
            _logger.warning("Express %s : %s", self.tracking_number, e)
            return self._express_fail("Express injoignable : %s" % e, request_body)

        response_body = resp.text[:20000]
        try:
            data = resp.json()
        except ValueError:
            data = {}
        result = _express_result(data, shipment['pkgSn'])
        tracking = result.get('trackingNumber')
        if resp.ok and tracking and result.get('creationStatus') is not False:
            self.env['skybox.express.log']._add(
                self.id, shipment['pkgSn'], str(tracking), request_body, response_body)
            self.write({
                'express_state': 'sent',
                'express_tracking_number': str(tracking),
                'express_message': "Expedition creee : %s" % tracking,
                'express_date': fields.Datetime.now(),
                'express_request': request_body,
                'express_response': response_body,
            })
            return True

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
        return self._express_fail(message, request_body, response_body)

    def _express_box_info(self):
        """Colis dans la reponse de l'app (/skybox/api/pack)."""
        self.ensure_one()
        label = self.express_label
        return {
            'parcel': self.tracking_number or None,
            'skybill': self._express_pkg_sn() or None,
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
    ship_to_address2 = fields.Char(string="Complement d'adresse")
    ship_to_state = fields.Char(string="Region")
    ship_to_zip = fields.Char(string="Code postal")

    # Resume des expeditions des colis (suivi de chaque colis, separes par
    # une virgule). Sur les anciens ordres : l'expedition unique de l'ordre.
    express_state = fields.Selection(tracking=True)
    express_tracking_number = fields.Char(tracking=True)
    express_pending = fields.Boolean(
        string="Colis a envoyer a Express", compute='_compute_express_pending',
        help="Au moins un colis de l'ordre n'a pas encore d'expedition Express.")

    express_legacy_multi = fields.Boolean(
        string="Une seule etiquette pour plusieurs colis",
        compute='_compute_express_pending',
        help="Ancien envoi Express : une seule expedition pour plusieurs "
             "colis. Interdit (une etiquette par colis) : annuler chez Express "
             "puis refaire l'envoi par colis.")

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
                "L'ordre %s a ete envoye a Express en UNE seule expedition (%s) "
                "pour %s colis : son etiquette couvre plusieurs colis et ne "
                "peut pas etre imprimee (une etiquette par colis). Annulez "
                "cette expedition chez Express, puis cliquez \"Refaire l'envoi "
                "Express par colis\" sur l'ordre."
                % (order.name, order.express_tracking_number,
                   len(order._express_boxes())))

    def action_express_redo_per_parcel(self):
        """Ancien envoi unique pour plusieurs colis (deja annule chez Express) :
        efface cette expedition pour que chaque colis soit envoye avec son
        propre Skybill et sa propre etiquette (Envoyer a Express, ou scan du
        packer)."""
        if not (self.env.user.has_group('skybox_custom.group_skybox_manager')
                or self.env.user.has_group('skybox_custom.group_skybox_admin')):
            raise UserError("Reserve aux managers / administrateurs Skybox.")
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
            trackings = ", ".join(done.mapped('express_tracking_number'))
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
        name = "Etiquette %s" % shipment.express_tracking_number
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
                raise UserError("Un batch ne s'envoie pas a Express : "
                                "envoyez l'ordre %s lui-meme." % order.name)
            if order.is_group:
                raise UserError(order._express_group_message())
            if order.state not in ('packed', 'ready', 'dispatched'):
                raise UserError("L'ordre %s doit etre Packed avant l'envoi a "
                                "Express." % order.name)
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
            if not order.package_code:
                order.package_code = order.reference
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
        return ("%s est une commande groupee : chaque colis part chez Express "
                "avec son propre Skybill. Scannez / emballez : %s"
                % (self.name, ", ".join(k.skybill_number or k.name for k in kids)))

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
            raise UserError("L'ordre %s n'est pas encore picke." % self.name)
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
            raise UserError("Le colis %s est manquant : il ne part pas chez "
                            "Express." % box.tracking_number)
        if not self._express_boxes():
            raise UserError("L'ordre %s n'a aucun colis a expedier." % self.name)
        if carton_code and not self.express_tracking_number:
            self.package_code = carton_code
        if not self.package_code:
            self.package_code = self.reference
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
