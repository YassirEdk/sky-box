# -*- coding: utf-8 -*-
"""Transporteur Express (MedActis Express) : creation des expeditions.

Quand le packer scanne un ordre picke dans l'app mobile, l'ordre passe en
Packed puis son carton est cree chez Express :
    POST {URL Express}/shipments/create   (en-tete X-API-KEY)
Le numero de suivi Express est garde sur l'ordre et pre-remplit le
transporteur de l'expedition.
"""
import json
import logging

import requests

from odoo import api, fields, models
from odoo.exceptions import UserError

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


class SkyboxPreparationOrder(models.Model):
    _inherit = 'skybox.preparation.order'

    # Adresse de livraison : complements demandes par Express.
    ship_to_email = fields.Char(string="Email")
    ship_to_address2 = fields.Char(string="Complement d'adresse")
    ship_to_state = fields.Char(string="Region")
    ship_to_zip = fields.Char(string="Code postal")

    express_state = fields.Selection(
        selection=[('sent', "Envoye"), ('error', "Erreur")],
        string="Envoi Express", readonly=True, copy=False, tracking=True)
    express_tracking_number = fields.Char(
        string="Suivi Express", readonly=True, copy=False, tracking=True,
        index=True)
    express_message = fields.Char(string="Reponse Express", readonly=True, copy=False)
    express_date = fields.Datetime(string="Envoye a Express le", readonly=True, copy=False)
    express_request = fields.Text(string="JSON envoye", readonly=True, copy=False)
    express_response = fields.Text(string="JSON recu", readonly=True, copy=False)
    express_label = fields.Binary(string="Etiquette Express", attachment=True,
                                  readonly=True, copy=False)
    express_label_filename = fields.Char(string="Fichier etiquette", copy=False)

    # ------------------------------------------------------------------
    # Parametres
    # ------------------------------------------------------------------
    @api.model
    def _express_param(self, name, default=False):
        return (self.env['ir.config_parameter'].sudo().get_param(
            EXPRESS_PARAM % name) or default)

    # ------------------------------------------------------------------
    # Payload
    # ------------------------------------------------------------------
    def _express_lines(self):
        """Colis du carton : ceux des ordres d'une commande groupee, sans les
        colis manquants."""
        self.ensure_one()
        lines = self.line_ids
        if self.is_group:
            lines = self.child_ids.filtered(
                lambda c: c.state != 'cancelled').line_ids
        return lines.filtered(lambda l: l.pick_state != 'MISSING')

    def _express_payload(self):
        self.ensure_one()
        param = self._express_param
        lines = self._express_lines()
        parcels = lines.mapped('parcel_id')
        items = parcels.mapped('line_ids')

        total_price = sum(items.mapped('subtotal')) or sum(parcels.mapped('declared_value'))
        currency = (items.mapped('currency_id')[:1].name
                    or parcels.mapped('declared_currency_id')[:1].name
                    or param('currency', DEFAULT_CURRENCY))
        quantity = int(sum(items.mapped('quantity'))) or len(lines)
        weight = (sum(lines.mapped('weight')) or self.total_weight
                  or sum(parcels.mapped('actual_weight')))
        descriptions = []
        for desc in items.mapped('description'):
            desc = (desc or '').strip()
            if desc and desc != '/' and desc not in descriptions:
                descriptions.append(desc)
        description = ', '.join(descriptions)[:250] or param('description', 'Colis')

        partner = self.partner_id
        country = self.ship_to_country_id.with_context(lang='en_US')
        return {
            'pkgSn': self.skybill_number or False,
            'cartonSn': self.package_code or self.reference or False,
            'consigneeName': self.ship_to_name or partner.name or False,
            'consigneePhoneNumber': self.ship_to_phone or partner.phone or False,
            'consigneeEmail': self.ship_to_email or partner.email or False,
            'consigneeAddress1': self.ship_to_address or False,
            'consigneeAddress2': self.ship_to_address2 or False,
            'consigneeCity': self.ship_to_city or False,
            'consigneeState': self.ship_to_state or False,
            'consigneeCountry': country.name or False,
            'consigneePostCode': _post_code(self.ship_to_zip),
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

    # ------------------------------------------------------------------
    # Envoi
    # ------------------------------------------------------------------
    def _express_fail(self, message, request_body=None, response_body=None):
        self.write({
            'express_state': 'error',
            'express_message': message[:500],
            'express_date': fields.Datetime.now(),
            'express_request': request_body,
            'express_response': response_body,
        })
        return False

    def _send_express(self):
        """Cree le carton chez Express. Retourne True si Express a renvoye un
        numero de suivi. Deja envoye : ne renvoie pas (pas de doublon)."""
        self.ensure_one()
        if self.express_tracking_number:
            return True
        api_key = self._express_param('api_key')
        if not api_key:
            return self._express_fail(
                "Cle API Express manquante (Parametres > Transporteur Express).")
        url = self._express_param('url', DEFAULT_EXPRESS_URL).rstrip('/') + '/shipments/create'

        shipment = self._express_payload()
        missing = [label for key, label in REQUIRED_FIELDS if not shipment.get(key)]
        if missing:
            return self._express_fail("Champs manquants : %s" % ", ".join(missing))
        if len(str(shipment['pkgSn'])) > 50:
            return self._express_fail("Skybill trop long pour Express (50 caracteres max).")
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
            _logger.warning("Express %s : %s", self.name, e)
            return self._express_fail("Express injoignable : %s" % e, request_body)

        response_body = resp.text[:20000]
        try:
            data = resp.json()
        except ValueError:
            data = {}
        result = self._express_result(data, shipment['pkgSn'])
        tracking = result.get('trackingNumber')
        if resp.ok and tracking and result.get('creationStatus') is not False:
            vals = {
                'express_state': 'sent',
                'express_tracking_number': str(tracking),
                'express_message': "Expedition creee : %s" % tracking,
                'express_date': fields.Datetime.now(),
                'express_request': request_body,
                'express_response': response_body,
            }
            # Pre-remplit l'expedition (Expedie) avec le suivi Express.
            if not self.carrier_tracking_number:
                vals.update(carrier=EXPRESS_CARRIER,
                            carrier_tracking_number=str(tracking))
            self.write(vals)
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

    def _express_fetch_label(self):
        """POST {URL Express}/shipments/label -> PDF de l'etiquette, garde sur
        l'ordre. Reponse : {"status": 201, "data": {"pkgSn", "trackingNumber",
        "pdfBase64", "contentType"}}. Retourne True si l'etiquette est la."""
        self.ensure_one()
        if not self.express_tracking_number:
            return False
        api_key = self._express_param('api_key')
        url = self._express_param('url', DEFAULT_EXPRESS_URL).rstrip('/') + '/shipments/label'
        try:
            resp = requests.post(
                url, json={'reference': self.express_tracking_number},
                timeout=EXPRESS_TIMEOUT,
                headers={'Content-Type': 'application/json', 'X-API-KEY': api_key or ''})
            data = resp.json()
        except (requests.RequestException, ValueError) as e:
            _logger.warning("Etiquette Express %s : %s", self.name, e)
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

    @api.model
    def _express_result(self, data, pkg_sn):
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
        """Cree l'expedition Express, recupere l'etiquette et l'envoie a
        l'imprimante, avec une notification du resultat. Un echec Express ne
        bloque rien : le message reste sur l'ordre (bouton Envoyer a Express)."""
        for order in self:
            if order._send_express() and not order.express_label:
                if order._express_fetch_label():
                    order._print_label()
            ok = order.express_state == 'sent'
            self.env.user._bus_send('simple_notification', {
                'title': "Express" if ok else "Envoi Express",
                'message': "%s : %s" % (order.name, order.express_message or ''),
                'type': 'success' if ok else 'warning',
                'sticky': not ok,
            })

    def action_packed(self):
        """Bouton Packed : apres l'emballage, le carton part automatiquement
        chez Express et l'etiquette s'imprime. (Depuis l'app, _express_pack
        s'en charge lui-meme : contexte skybox_no_express_auto.)"""
        res = super().action_packed()
        if self.env.context.get('skybox_no_express_auto'):
            return res
        # Une etiquette par colis : chaque ordre emballe part chez Express
        # avec son propre Skybill, y compris un ordre de commande groupee
        # (le Skybill SBC de la commande groupee n'est pas envoye).
        cartons = self.filtered(
            lambda o: not o.is_batch and not o.is_group
            and o.state in ('packed', 'ready') and not o.express_tracking_number)
        cartons._express_ship_and_print()
        return res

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
        """Ordre a emballer, par Skybill, nom, reference ou numero de tracking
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
            order = self.search(base + [('line_ids.tracking_number', '=ilike', code)],
                                order='id desc', limit=1)
        return order

    def _express_pack(self, carton_code=False):
        """Packed (si pas encore fait) avec le code carton scanne, puis envoi
        a Express. Leve UserError si l'ordre n'est pas pret a emballer."""
        self.ensure_one()
        if self.is_group:
            raise UserError(self._express_group_message())
        self._check_open()
        if self.state in ('new', 'picking'):
            raise UserError("L'ordre %s n'est pas encore picke." % self.name)
        if carton_code and not self.express_tracking_number:
            self.package_code = carton_code
        if self.state == 'picked':
            # Packed (la commande groupee suit via _sync_from_children).
            self.with_context(skybox_no_express_auto=True).action_packed()
        already_sent = bool(self.express_tracking_number)
        if not self._send_express():
            return False
        # Nouvelle expedition : etiquette imprimee sur le poste du packer.
        # Rescan d'un ordre deja envoye : on ne reimprime pas (bouton dans Odoo).
        if not already_sent or not self.express_label:
            if self._express_fetch_label():
                self._print_label(self.env.user)
        return True
