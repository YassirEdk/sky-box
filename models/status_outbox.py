# -*- coding: utf-8 -*-
"""File d'envoi des etapes des ordres de preparation vers Shiplik.

L'etape change tout de suite dans Odoo ; son envoi au backoffice ne se fait
plus dans la requete de l'agent (qui attendait Shiplik jusqu'a 15 s et
bloquait un worker) mais par un cron declenche immediatement :
- chaque etape est mise en file avec ses donnees du moment (operateur, date,
  colis), donc aucune etape n'est perdue meme si plusieurs s'enchainent
  dans la meme seconde (Picking -> Picked au meme scan) ;
- la file est envoyee dans l'ordre, ordre par ordre ; une erreur passagere
  (reseau, 401, 5xx) arrete l'ordre et le cron reessaie, dans le meme ordre ;
- ordre en demande d'annulation chez Shiplik : ses etapes attendent la
  decision de l'entrepot."""
import json
import logging
from datetime import timedelta

import requests

from odoo import api, fields, models

_logger = logging.getLogger(__name__)

STATUS_PATH = '/v1/integrations/wms/preparation-orders/%s/status'
# Appel fait par le cron (plus dans la requete de l'agent).
STATUS_TIMEOUT = 10
KEEP_SENT_DAYS = 30


class SkyboxStatusOutbox(models.Model):
    _name = 'skybox.status.outbox'
    _description = "Shiplik step to send"
    _order = 'id'

    order_id = fields.Many2one('skybox.preparation.order', string="Order",
                               required=True, index=True, ondelete='cascade')
    status = fields.Char(string="Step", required=True)
    payload = fields.Text(string="JSON to send", required=True)
    state = fields.Selection([('queued', "To send"), ('sent', "Sent"), ('error', "Error")],
                             string="Status", default='queued', required=True, index=True)
    attempts = fields.Integer(string="Attempts")
    sent_at = fields.Datetime(string="Sent on")
    message = fields.Char(string="Shiplik response")

    @api.model
    def _trigger(self):
        """Reveille le cron d'envoi tout de suite (apres le commit)."""
        cron = self.env.ref('skybox_custom.cron_skybox_send_status_outbox',
                            raise_if_not_found=False)
        if cron:
            cron.sudo()._trigger()

    @api.model
    def _cron_send(self):
        """Envoie la file, ordre par ordre, dans l'ordre des etapes."""
        Order = self.env['skybox.preparation.order']
        order_ids = self.search([('state', '=', 'queued')]).mapped('order_id').ids
        for order in Order.browse(order_ids):
            if order.cancel_state == 'requested':
                continue
            for row in self.search([('order_id', '=', order.id), ('state', '=', 'queued')]):
                outcome = order._post_status(row)
                if outcome in ('retry', 'blocked'):
                    break
            # Chaque ordre est valide a part : un plantage plus loin ne
            # renverra pas ce qui est deja accepte par Shiplik.
            self.env.cr.commit()
        self.search([('state', '=', 'sent'),
                     ('sent_at', '<', fields.Datetime.now() - timedelta(days=KEEP_SENT_DAYS))]).unlink()


class SkyboxPreparationOrder(models.Model):
    _inherit = 'skybox.preparation.order'

    status_outbox_ids = fields.One2many('skybox.status.outbox', 'order_id',
                                        string="Steps to send", readonly=True)

    def _send_status(self):
        """Met l'etape a envoyer (pending_status) dans la file d'envoi, avec
        ses donnees du moment, et reveille le cron. Pas d'appel HTTP ici."""
        Outbox = self.env['skybox.status.outbox'].sudo()
        for order in self:
            status = order.pending_status
            if not status:
                continue
            if Outbox.search_count([('order_id', '=', order.id), ('status', '=', status),
                                    ('state', '=', 'queued')]):
                continue
            Outbox.create({
                'order_id': order.id,
                'status': status,
                'payload': json.dumps(order._status_payload(status)),
            })
        Outbox._trigger()

    def _post_status(self, row):
        """POST {URL Shiplik}/v1/integrations/wms/preparation-orders/{orderId}/status
        d'une etape de la file. Retourne 'sent', 'error' (refus definitif :
        400, 404, 409), 'retry' (reseau, 401, 5xx : le cron reessaie) ou
        'blocked' (ordre en demande d'annulation chez Shiplik)."""
        self.ensure_one()
        status = row.status
        key, base = self.env['skybox.api.key']._skybox_wms_base()
        now = fields.Datetime.now()
        if not key:
            self.write({'sync_message': "Aucune API externe Shiplik configuree "
                                        "(Configuration > API management).",
                        'sync_date': now})
            return 'retry'
        auth_headers, params = key._build_request()
        headers = {'Content-Type': 'application/json'}
        headers.update(auth_headers)
        url = base + STATUS_PATH % self.name
        row.attempts += 1
        try:
            response = requests.post(url, data=row.payload.encode('utf-8'),
                                     headers=headers, params=params, timeout=STATUS_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            _logger.warning("Skybox status %s %s : %s", self.name, status, exc)
            msg = "Shiplik injoignable, nouvel essai automatique: %s" % exc
            row.message = msg[:250]
            self.write({'sync_message': msg, 'sync_date': now})
            return 'retry'
        try:
            body = response.json()
        except ValueError:
            body = {}
        if not isinstance(body, dict):
            body = {}
        code = response.status_code
        message = body.get('message') or ''
        if 200 <= code < 300:
            msg = "%s accepte par Shiplik%s." % (
                status, " (deja recu)" if body.get('duplicate') else '')
            row.write({'state': 'sent', 'sent_at': now, 'message': msg})
            vals = {'last_sent_status': status, 'sync_date': now, 'sync_message': msg}
            # Plus rien en file pour cet ordre : tout est envoye.
            if not self.status_outbox_ids.filtered(lambda r: r.state == 'queued'):
                vals.update({'sync_state': 'sent', 'pending_status': False})
            self.write(vals)
            return 'sent'
        err = body.get('errorCode') or body.get('code')
        if code == 409 and err == 'ORDER_CANCELLED':
            # Ordre annule ou en cours d'annulation chez Shiplik : l'etape
            # reste en file (reprise si l'annulation est refusee) et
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
            row.message = vals['sync_message'][:250]
            self.write(vals)
            self.message_post(body=vals['sync_message'])
            return 'blocked'
        if code in (400, 404, 409):
            # Refus definitif : l'ordre n'est PAS annule. Envoi en Erreur,
            # etape gardee (bouton Renvoyer apres correction), responsables
            # alertes. Les etapes suivantes de la file partent quand meme.
            extra = (" (etat Shiplik: %s)" % body.get('current')
                     if body.get('current') else '')
            reason = "Envoi %s refuse par Shiplik - HTTP %s %s : %s%s" % (
                status, code, err or '', message, extra)
            row.write({'state': 'error', 'sent_at': now, 'message': reason[:250]})
            self.write({'sync_state': 'error', 'sync_date': now, 'sync_message': reason})
            self.message_post(body=reason)
            self._alert_managers(reason)
            return 'error'
        # 401 / 5xx : passager, l'etape reste en file.
        msg = "HTTP %s %s, nouvel essai automatique." % (code, message or response.reason)
        row.message = msg[:250]
        self.write({'sync_date': now, 'sync_message': msg})
        return 'retry'

    def _sync_notification(self, cancel=False):
        """Etape en file d'envoi : notification "envoi en cours" (le resultat
        reste visible sur la fiche, Envoi Shiplik)."""
        if cancel:
            return super()._sync_notification(cancel=cancel)
        queued = self.filtered(lambda o: o.sync_state == 'pending' and o.pending_status)
        for order in queued:
            self.env.user._bus_send('simple_notification', {
                'title': "Shiplik",
                'message': "%s : etape %s en cours d'envoi a Shiplik." % (
                    order.name, order.pending_status),
                'type': 'info',
                'sticky': False,
            })
        return super(SkyboxPreparationOrder, self - queued)._sync_notification(cancel=cancel)
