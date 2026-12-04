# -*- coding: utf-8 -*-
"""Shiplik (backoffice) : ce qu'Odoo pousse a l'etape expedition.

Mode API (partenaire integre) : Odoo cree l'expedition Express de chaque
colis, puis pousse vers le backoffice :
  1. le tracking Express de chaque Skybill de l'ordre :
       POST /v1/integrations/odoo/preparation-orders/{orderId}/express
  2. la composition des cartons (= sacs d'expedition, cartonSn du manifeste),
     avec le poids a la fermeture :
       POST /v1/integrations/odoo/expedition-bags
  3. les corrections : re-pousser la bonne valeur (le backoffice trace
     l'ancienne) tant que l'expedition est en preparation ;
  4. apres cloture (EXPEDITION_CLOSED) : une demande de changement
       POST /v1/integrations/odoo/expedition-change-requests

Cle et serveur : la cle "API externe" du backoffice (API management), la
meme que pour les statuts et mouvements. Chaque appel est journalise avec
son X-Shiplik-Request-Id (skybox.shiplik.log).

Tout part juste apres le commit (sans bloquer l'agent sur une erreur
reseau) ; le cron rattrape ce qui n'est pas parti. Les refus par ligne
(accepted / code) sont gardes sur le colis ou le carton.
"""
import json
import logging

import requests

from odoo import _, SUPERUSER_ID, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

API_PREFIX = '/v1/integrations/odoo'
TIMEOUT = 20
EXPRESS_BATCH = 500
BAGS_BATCH = 100
# Codes HTTP definitifs : ne pas re-tenter tel quel.
PERMANENT_HTTP = (400, 404, 409, 422)

PUSH_STATES = [
    ('pending', "To send"),
    ('sent', "Sent"),
    ('refused', "Refused"),
    ('locked', "Shipment closed"),
]


def _dump(value):
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


class SkyboxShiplikLog(models.Model):
    """Journal des appels au backoffice (rapprochement par Request-Id)."""
    _name = 'skybox.shiplik.log'
    _description = "Shiplik log (shipment)"
    _order = 'id desc'

    date = fields.Datetime(string="Date", default=fields.Datetime.now, readonly=True)
    endpoint = fields.Char(string="Call", readonly=True)
    status_code = fields.Integer(string="HTTP", readonly=True)
    request_id = fields.Char(string="X-Shiplik-Request-Id", index=True, readonly=True)
    order_id = fields.Many2one('skybox.preparation.order', string="Order",
                               index=True, readonly=True, ondelete='set null')
    carton_id = fields.Many2one('skybox.expedition.carton', string="Carton",
                                index=True, readonly=True, ondelete='set null')
    summary = fields.Char(string="Result", readonly=True)
    request_json = fields.Text(string="JSON sent", readonly=True)
    response_json = fields.Text(string="JSON received", readonly=True)

    @api.model
    def _call(self, path, payload, order=False, carton=False):
        """POST au backoffice. Retourne (status_code, body, request_id) ;
        status_code = 0 si le backoffice est injoignable ou non configure."""
        key, base = self.env['skybox.api.key'].sudo()._skybox_wms_base()
        url = base + API_PREFIX + path
        log_vals = {'endpoint': "POST %s" % (API_PREFIX + path),
                    'order_id': order.id if order else False,
                    'carton_id': carton.id if carton else False,
                    'request_json': _dump(payload)}
        if not key:
            self.sudo().create(dict(log_vals, summary="Aucune API externe backoffice "
                                                      "(Configuration > API management)."))
            return 0, {}, False
        auth_headers, params = key._build_request()
        headers = {'Content-Type': 'application/json'}
        headers.update(auth_headers)
        try:
            resp = requests.post(url, json=payload, headers=headers,
                                 params=params, timeout=TIMEOUT)
        except requests.RequestException as e:
            _logger.warning("Shiplik %s : %s", path, e)
            self.sudo().create(dict(log_vals, summary="Injoignable : %s" % e))
            return 0, {}, False
        try:
            body = resp.json()
        except ValueError:
            body = {}
        request_id = resp.headers.get('X-Shiplik-Request-Id') or False
        if isinstance(body, dict):
            summary = ("accepted=%s refused=%s" % (body.get('accepted'), body.get('refused'))
                       if 'refused' in body else
                       (body.get('code') or body.get('status') or body.get('message') or ''))
        else:
            summary = ''
        self.sudo().create(dict(log_vals, status_code=resp.status_code,
                                request_id=request_id,
                                summary=("HTTP %s %s" % (resp.status_code, summary))[:250],
                                response_json=_dump(body) if body else resp.text[:20000]))
        return resp.status_code, body if isinstance(body, dict) else {}, request_id

    @api.model
    def _schedule(self):
        """Envoi juste apres le commit ; le cron rattrape le reste."""
        cr = self.env.cr
        if cr.postcommit.data.get('skybox_shiplik_send'):
            return
        cr.postcommit.data['skybox_shiplik_send'] = True
        registry = self.env.registry

        def send():
            try:
                with registry.cursor() as new_cr:
                    api.Environment(new_cr, SUPERUSER_ID, {})['skybox.shiplik.log']._send_pending()
            except Exception:  # noqa: BLE001
                _logger.exception("Shiplik : envoi apres commit en echec")

        cr.postcommit.add(send)

    @api.model
    def _send_pending(self):
        """Pousse les trackings puis les cartons en attente. Lignes
        verrouillees (SKIP LOCKED) : l'envoi apres commit et le cron ne
        traitent jamais les memes en meme temps."""
        self.env.cr.execute("""
            SELECT id FROM skybox_preparation_order_line
             WHERE shiplik_state = 'pending' AND express_tracking_number IS NOT NULL
             ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED""", [EXPRESS_BATCH])
        lines = self.env['skybox.preparation.order.line'].browse(
            [r[0] for r in self.env.cr.fetchall()])
        for order in lines.mapped('order_id'):
            order._shiplik_push_express()
        self.env.cr.execute("""
            SELECT id FROM skybox_expedition_carton WHERE shiplik_state = 'pending'
             ORDER BY id LIMIT %s FOR UPDATE SKIP LOCKED""", [BAGS_BATCH])
        cartons = self.env['skybox.expedition.carton'].browse([r[0] for r in self.env.cr.fetchall()])
        if cartons:
            cartons._shiplik_push_bags()

    @api.model
    def _cron_send(self):
        self._send_pending()


class SkyboxPreparationOrderLine(models.Model):
    _inherit = 'skybox.preparation.order.line'

    # --- Tracking pousse au backoffice ---
    shiplik_state = fields.Selection(PUSH_STATES, string="Backoffice (tracking)",
                                     index=True, copy=False, readonly=True)
    shiplik_tracking = fields.Char(string="Tracking pushed", copy=False, readonly=True)
    shiplik_code = fields.Char(string="Backoffice code", copy=False, readonly=True)
    shiplik_message = fields.Char(string="Backoffice response", copy=False, readonly=True)
    shiplik_request_id = fields.Char(string="Request-Id (tracking)", copy=False, readonly=True)
    # --- Carton d'expedition (code carton = cartonSn du manifeste) ---
    carton_id = fields.Many2one(
        'skybox.expedition.carton', string="Carton", index=True, copy=False,
        ondelete='set null',
        help="Carton code given by the agent: the parcel becomes Ready to ship.")

    def write(self, vals):
        old_bags = self.mapped('carton_id') if 'carton_id' in vals else None
        if vals.get('express_tracking_number'):
            # Nouveau tracking (ou correction) : a pousser au backoffice.
            vals = dict(vals, shiplik_state='pending', shiplik_code=False,
                        shiplik_message=False)
        res = super().write(vals)
        if old_bags is not None:
            # Contenu des cartons modifie : les re-pousser (ancien et nouveau).
            (old_bags | self.mapped('carton_id')).write({'shiplik_state': 'pending'})
        if vals.get('express_tracking_number') or old_bags is not None:
            self.env['skybox.shiplik.log']._schedule()
        if vals.get('express_tracking_number'):
            # Etiquette Express creee : le colis est emballe, il sort de son
            # batch (carte a part dans la colonne Packed du tableau).
            self._leave_batch()
        if old_bags is not None:
            # Colis affecte a un carton : Pret a expedier ; l'ordre y passe
            # quand tous ses colis ont un carton.
            self.mapped('order_id')._carton_sync()
        return res

    def _shiplik_skybill(self):
        """Skybill du colis (cartons : toujours le Skybill enfant du colis)."""
        self.ensure_one()
        return self._express_pkg_sn()

    def _shiplik_express_skybill(self):
        """Skybill du tracking pousse (.../express) : celui de l'expedition
        Express (Skybill de la commande pour une consolidation)."""
        self.ensure_one()
        return self._express_ship_sn()


class SkyboxPreparationOrder(models.Model):
    _inherit = 'skybox.preparation.order'

    def _shiplik_order_ref(self):
        """orderId transmis par le backoffice (la commande groupee pour un
        ordre de regroupement)."""
        self.ensure_one()
        return (self.parent_id or self).name

    def _shiplik_push_express(self):
        """POST .../preparation-orders/{orderId}/express : tracking Express
        de chaque Skybill de l'ordre pas encore pousse (ou corrige)."""
        self.ensure_one()
        lines = self._express_boxes().filtered(
            lambda l: l.express_tracking_number and (
                l.shiplik_state == 'pending'
                or l.shiplik_tracking != l.express_tracking_number))
        lines = lines.filtered(lambda l: l.shiplik_state != 'locked'
                               or l.shiplik_tracking != l.express_tracking_number)
        if not lines:
            return True
        Log = self.env['skybox.shiplik.log']
        for start in range(0, len(lines), EXPRESS_BATCH):
            batch = lines[start:start + EXPRESS_BATCH]
            # Skybill -> colis. Consolidation : une seule expedition, envoyee
            # avec le Skybill de la commande (tous ses colis ont ce suivi).
            by_skybill = {}
            for line in batch:
                sb = line._shiplik_express_skybill()
                by_skybill[sb] = by_skybill.get(sb, line.browse()) | line
            payload = {
                'operator': (self.env.user.login or str(self.env.user.id))[:100],
                'shipments': [{'skybillNumber': sb, 'trackingNumber': lines[:1].express_tracking_number}
                              for sb, lines in by_skybill.items()],
            }
            code, body, request_id = Log._call(
                '/preparation-orders/%s/express' % self._shiplik_order_ref(),
                payload, order=self)
            if code == 0 or code in (401, 403, 429) or code >= 500:
                batch.write({'shiplik_message': "Backoffice indisponible (HTTP %s), "
                                                "nouvel essai automatique." % code})
                continue
            if not (200 <= code < 300):
                err = body.get('code') or ('HTTP %s' % code)
                batch.write({'shiplik_state': 'refused', 'shiplik_code': err,
                             'shiplik_message': (body.get('message') or err)[:250],
                             'shiplik_request_id': request_id})
                continue
            seen = set()
            for result in body.get('results') or []:
                line = by_skybill.get(result.get('skybillNumber'))
                if not line:
                    continue
                seen.update(line.ids)
                rcode = result.get('code')
                if result.get('accepted') or result.get('duplicate'):
                    vals = {'shiplik_state': 'sent', 'shiplik_code': False,
                            'shiplik_tracking': line[:1].express_tracking_number,
                            'shiplik_message': "Doublon (deja enregistre)" if result.get('duplicate') else False}
                elif rcode == 'EXPEDITION_CLOSED':
                    vals = {'shiplik_state': 'locked', 'shiplik_code': rcode,
                            'shiplik_message': (result.get('message') or
                                                "Expedition cloturee : faire une demande de changement.")[:250]}
                else:
                    vals = {'shiplik_state': 'refused', 'shiplik_code': rcode,
                            'shiplik_message': (result.get('message') or rcode or '')[:250]}
                vals['shiplik_request_id'] = request_id
                # super().write : ne pas repasser la ligne en "A envoyer".
                super(SkyboxPreparationOrderLine, line).write(vals)
            missing = batch.filtered(lambda l: l.id not in seen)
            if missing:
                missing.write({'shiplik_message': "Pas de resultat du backoffice pour ce Skybill, "
                                                  "nouvel essai automatique."})
        return True

    def action_packed(self):
        res = super().action_packed()
        # Colis deja tous dans un carton : directement Pret a expedier.
        self.filtered(lambda o: o.state == 'packed')._carton_sync()
        return res

    def _carton_sync(self):
        """Code carton de l'ordre = codes de ses colis (envoye a Skybox en
        packageCode) ; Packed -> Pret a expedier quand tous les colis
        emballes ont un carton."""
        for order in self.filtered(lambda o: not o.is_batch and not o.is_group):
            boxes = order._express_boxes()
            codes = []
            for name in boxes.mapped('carton_id.name'):
                if name not in codes:
                    codes.append(name)
            code = ", ".join(codes) or False
            if order.package_code != code:
                super(SkyboxPreparationOrder, order).write({'package_code': code})
            # Chaque colis doit avoir SON carton (all() d'un recordset vide
            # serait vrai : on teste colis par colis).
            if (order.state == 'packed' and boxes
                    and all(box.carton_id for box in boxes)
                    and not order._cancel_blocked()):
                order.action_ready()
        return True

    def action_shiplik_push(self):
        """Bouton : re-pousse maintenant les trackings et cartons de l'ordre."""
        for order in self:
            lines = order._express_boxes().filtered('express_tracking_number')
            super(SkyboxPreparationOrderLine, lines.filtered(
                lambda l: l.shiplik_state != 'locked')).write({'shiplik_state': 'pending'})
            order._shiplik_push_express()
            cartons = lines.mapped('carton_id')
            if cartons:
                cartons.write({'shiplik_state': 'pending'})
                cartons._shiplik_push_bags()
        return True


class SkyboxExpeditionCarton(models.Model):
    """Carton d'expedition : un code (CTN-...) scanne par l'agent, cree au
    premier scan. Affecter un colis emballe a un carton le passe en "Pret a
    expedier" ; l'ordre y passe quand tous ses colis ont un carton. Le
    carton (cartonSn du manifeste) est pousse au backoffice avec ses
    Skybills, puis avec son poids a la fermeture."""
    _name = 'skybox.expedition.carton'
    _description = "Shipping carton"
    _order = 'id desc'

    name = fields.Char(string="Carton code", required=True, index=True, readonly=True)
    line_ids = fields.One2many('skybox.preparation.order.line', 'carton_id',
                               string="Carton parcels")
    parcel_count = fields.Integer(string="Parcels", compute='_compute_parcel_count')
    closed = fields.Boolean(string="Closed", copy=False, readonly=True)
    weight_kg = fields.Float(string="Weight (kg)", digits=(12, 3), copy=False)
    created_by = fields.Many2one('res.users', string="Created by", readonly=True,
                                 default=lambda self: self.env.user)
    shiplik_bag_number = fields.Char(string="Carton backoffice no.", copy=False, readonly=True)
    shiplik_status = fields.Char(string="Backoffice status", copy=False, readonly=True)
    shiplik_state = fields.Selection(PUSH_STATES, string="Backoffice", index=True,
                                     copy=False, readonly=True)
    shiplik_code = fields.Char(string="Backoffice code", copy=False, readonly=True)
    shiplik_message = fields.Char(string="Backoffice response", copy=False, readonly=True)
    shiplik_request_id = fields.Char(string="X-Shiplik-Request-Id", copy=False, readonly=True)

    _sql_constraints = [('name_uniq', 'unique(name)', "This carton code already exists.")]

    @api.depends('line_ids')
    def _compute_parcel_count(self):
        for carton in self:
            carton.parcel_count = len(carton.line_ids)

    @api.model
    def _get_or_create(self, code):
        code = (code or '').strip()
        if not code:
            raise UserError(_("Missing carton code."))
        carton = self.search([('name', '=ilike', code)], limit=1)
        return carton or self.create({'name': code})

    def _shiplik_bag_payload(self):
        self.ensure_one()
        data = {
            'bagCode': self.name,
            'closed': bool(self.closed),
            'skybillNumbers': [l._shiplik_skybill() for l in self.line_ids],
        }
        if self.weight_kg:
            data['weightKg'] = round(self.weight_kg, 3)
        return data

    def _shiplik_push_bags(self):
        """POST .../expedition-bags : composition des cartons (et poids a la
        fermeture). Les trackings des colis partent d'abord."""
        cartons = self.filtered(lambda c: c.shiplik_state != 'locked')
        if not cartons:
            return True
        for order in cartons.mapped('line_ids.order_id'):
            order._shiplik_push_express()
        Log = self.env['skybox.shiplik.log']
        for start in range(0, len(cartons), BAGS_BATCH):
            batch = cartons[start:start + BAGS_BATCH]
            payload = {
                'operator': (self.env.user.login or str(self.env.user.id))[:100],
                'bags': [c._shiplik_bag_payload() for c in batch],
            }
            code, body, request_id = Log._call(
                '/expedition-bags', payload, carton=batch[0] if len(batch) == 1 else False)
            if code == 0 or code in (401, 403, 429) or code >= 500:
                batch.write({'shiplik_message': "Backoffice indisponible (HTTP %s), "
                                                "nouvel essai automatique." % code})
                continue
            if not (200 <= code < 300):
                err = body.get('code') or ('HTTP %s' % code)
                batch.write({'shiplik_state': 'refused', 'shiplik_code': err,
                             'shiplik_message': (body.get('message') or err)[:250],
                             'shiplik_request_id': request_id})
                continue
            by_code = {c.name: c for c in batch}
            for result in body.get('results') or []:
                carton = by_code.pop(result.get('bagCode'), None)
                if not carton:
                    continue
                rcode = result.get('code')
                vals = {'shiplik_request_id': request_id, 'shiplik_code': rcode or False,
                        'shiplik_status': result.get('status') or False,
                        'shiplik_message': (result.get('message') or '')[:250] or False}
                if result.get('bagNumber'):
                    vals['shiplik_bag_number'] = result['bagNumber']
                if result.get('accepted'):
                    vals['shiplik_state'] = 'sent'
                elif rcode == 'EXPEDITION_CLOSED':
                    vals['shiplik_state'] = 'locked'
                else:
                    vals['shiplik_state'] = 'refused'
                carton.write(vals)
            for carton in by_code.values():
                carton.write({'shiplik_message': "Pas de resultat du backoffice pour ce carton, "
                                                 "nouvel essai automatique."})
        return True

    # --- Actions (app mobile et Odoo) ---
    def _add_lines(self, lines):
        """Affecte les colis emballes a ce carton -> Pret a expedier."""
        self.ensure_one()
        if self.closed:
            raise UserError(_("Carton %s is closed: reopen it before adding a parcel.")
                            % self.name)
        for line in lines:
            if not line.express_tracking_display:
                raise UserError(_("Parcel %s is not packed yet (no Express label): scan its Skybill at packing first.")
                                % line.tracking_number)
            if line.carton_id and line.carton_id != self and line.carton_id.closed:
                raise UserError(_("Parcel %s is in the closed carton %s: reopen it first.")
                                % (line.tracking_number, line.carton_id.name))
        lines.filtered(lambda l: l.carton_id != self).write({'carton_id': self.id})
        return True

    def _remove_lines(self, lines):
        self.ensure_one()
        if self.closed:
            raise UserError(_("Carton %s is closed: reopen it first.") % self.name)
        lines = lines.filtered(lambda l: l.carton_id == self)
        if not lines:
            raise UserError(_("This parcel is not in carton %s.") % self.name)
        lines.write({'carton_id': False})
        return True

    def _close(self, weight_kg):
        self.ensure_one()
        if not self.line_ids:
            raise UserError(_("Carton %s is empty.") % self.name)
        try:
            weight = float(weight_kg or 0)
        except (TypeError, ValueError):
            weight = 0.0
        if weight <= 0:
            raise UserError(_("Carton weight required (kg > 0) to close it."))
        self.write({'closed': True, 'weight_kg': weight, 'shiplik_state': 'pending'})
        self.env['skybox.shiplik.log']._schedule()
        return True

    def _reopen(self):
        self.ensure_one()
        if self.shiplik_state == 'locked':
            raise UserError(_("The shipment of carton %s is closed by the backoffice: create a change request.") % self.name)
        self.write({'closed': False, 'shiplik_state': 'pending'})
        self.env['skybox.shiplik.log']._schedule()
        return True

    def action_shiplik_push_bag(self):
        self.write({'shiplik_state': 'pending'})
        self._shiplik_push_bags()
        return True


class SkyboxShiplikChangeRequest(models.Model):
    """Demande de changement apres cloture de l'expedition (EXPEDITION_CLOSED)."""
    _name = 'skybox.shiplik.change.request'
    _description = "Shipment change request (backoffice)"
    _order = 'id desc'

    expedition = fields.Char(string="Shipment (number or id)", required=True)
    kind = fields.Selection([('TRACKING', "Tracking"), ('CARTON', "Carton"),
                             ('OTHER', "Other")], string="Type", required=True,
                            default='TRACKING')
    skybill_number = fields.Char(string="Skybill")
    carton_code = fields.Char(string="Carton")
    description = fields.Text(string="Description", required=True)
    state = fields.Selection([('draft', "Draft"), ('pending', "Pending (backoffice)"),
                              ('refused', "Refused"), ('error', "Sending error")],
                             string="State", default='draft', readonly=True)
    request_ref = fields.Char(string="Backoffice requestId", readonly=True)
    response_code = fields.Char(string="Code", readonly=True)
    response_message = fields.Char(string="Message", readonly=True)
    request_id = fields.Char(string="X-Shiplik-Request-Id", readonly=True)

    def action_send(self):
        for rec in self:
            payload = {'expedition': rec.expedition, 'kind': rec.kind,
                       'description': rec.description}
            if rec.skybill_number:
                payload['skybillNumber'] = rec.skybill_number
            if rec.carton_code:
                payload['cartonCode'] = rec.carton_code
            code, body, request_id = self.env['skybox.shiplik.log']._call(
                '/expedition-change-requests', payload)
            vals = {'request_id': request_id, 'response_code': body.get('code') or False,
                    'response_message': (body.get('message') or '')[:250] or False}
            if 200 <= code < 300 and body.get('accepted'):
                vals.update(state='pending', request_ref=body.get('requestId') or False,
                            response_message=body.get('status') or 'PENDING')
            elif code in (400, 404, 409, 422) or body.get('accepted') is False:
                vals['state'] = 'refused'
            else:
                vals.update(state='error', response_message=vals['response_message']
                            or "Backoffice indisponible (HTTP %s)" % code)
            rec.write(vals)
        return True
