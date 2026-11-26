# -*- coding: utf-8 -*-
"""Impression des etiquettes sur les imprimantes de l'entrepot.

Le serveur ne peut pas joindre une imprimante du reseau local : c'est
l'agent d'impression (agent/skybox_print_agent.py), installe sur le PC
relie a l'imprimante, qui interroge Odoo chaque seconde :
    GET  /skybox/print/jobs                 -> etiquettes a imprimer
    POST /skybox/print/jobs/<id>/done       -> resultat de l'impression
(en-tete X-Printer-Token : jeton de l'imprimante).
"""
import base64
import io
import secrets
from datetime import timedelta

from odoo import api, fields, models
from odoo.exceptions import UserError

# Un job pris par l'agent mais jamais confirme est redonne apres ce delai.
CLAIM_TIMEOUT_MINUTES = 5
MAX_ATTEMPTS = 3
# Une meme etiquette redemandee dans ce delai n'est pas reimprimee (double-clic).
REPRINT_DELAY_SECONDS = 5


class SkyboxPrinter(models.Model):
    _name = 'skybox.printer'
    _description = "Imprimante d'etiquettes"
    _order = 'sequence, name'

    name = fields.Char(string="Nom", required=True,
                       help="Ex : Poste emballage 1")
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    is_default = fields.Boolean(
        string="Imprimante par defaut",
        help="Recoit les etiquettes des packers sans imprimante attitree.")
    test_mode = fields.Boolean(
        string="Mode test",
        help="L'agent n'imprime pas : il enregistre les PDF dans un dossier "
             "du PC (etiquettes_test). Pour verifier la chaine sans imprimante.")
    token = fields.Char(string="Jeton de l'agent", readonly=True, copy=False,
                        groups='base.group_system')
    user_ids = fields.One2many(
        comodel_name='res.users', inverse_name='skybox_printer_id',
        string="Packers")
    last_seen = fields.Datetime(string="Agent vu le", readonly=True)
    agent_online = fields.Boolean(string="Agent connecte",
                                  compute='_compute_agent_online')
    job_ids = fields.One2many(comodel_name='skybox.print.job',
                              inverse_name='printer_id', string="Impressions")
    pending_count = fields.Integer(string="En attente",
                                   compute='_compute_pending_count')

    def _compute_agent_online(self):
        limit = fields.Datetime.now() - timedelta(minutes=1)
        for printer in self:
            printer.agent_online = bool(printer.last_seen and printer.last_seen >= limit)

    def _compute_pending_count(self):
        counts = dict(self.env['skybox.print.job']._read_group(
            [('printer_id', 'in', self.ids), ('state', 'in', ('pending', 'printing'))],
            ['printer_id'], ['__count']))
        for printer in self:
            printer.pending_count = counts.get(printer, 0)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            vals.setdefault('token', secrets.token_urlsafe(32))
        return super().create(vals_list)

    def action_toggle_test_mode(self):
        for printer in self:
            printer.test_mode = not printer.test_mode

    def action_regenerate_token(self):
        for printer in self:
            printer.sudo().token = secrets.token_urlsafe(32)

    def action_print_test(self):
        """Etiquette de test : verifie la chaine Odoo -> agent -> imprimante."""
        self.ensure_one()
        from reportlab.lib.units import mm
        from reportlab.pdfgen import canvas
        buf = io.BytesIO()
        page = canvas.Canvas(buf, pagesize=(100 * mm, 150 * mm))  # etiquette 10x15
        page.setLineWidth(2)
        page.rect(5 * mm, 5 * mm, 90 * mm, 140 * mm)
        page.setFont('Helvetica-Bold', 26)
        page.drawCentredString(50 * mm, 110 * mm, "TEST SKYBOX")
        page.setFont('Helvetica', 12)
        page.drawCentredString(50 * mm, 90 * mm, self.name)
        page.drawCentredString(50 * mm, 80 * mm, fields.Datetime.to_string(
            fields.Datetime.context_timestamp(self, fields.Datetime.now())))
        page.drawCentredString(50 * mm, 60 * mm, "Si vous lisez ceci,")
        page.drawCentredString(50 * mm, 53 * mm, "l'imprimante fonctionne.")
        page.showPage()
        page.save()
        self.env['skybox.print.job'].create({
            'name': "Test - %s" % self.name,
            'printer_id': self.id,
            'pdf': base64.b64encode(buf.getvalue()),
            'filename': 'test_skybox.pdf',
        })
        return True

    @api.model
    def _for_user(self, user):
        """Imprimante du packer, sinon l'imprimante par defaut."""
        printer = user.skybox_printer_id.filtered('active')
        return printer or self.search([('is_default', '=', True)], limit=1) \
            or self.search([], limit=1)

    @api.model
    def _from_token(self, token):
        if not token:
            return self.browse()
        return self.sudo().search([('token', '=', token)], limit=1)


class SkyboxPrintJob(models.Model):
    _name = 'skybox.print.job'
    _description = "Etiquette a imprimer"
    _order = 'id desc'

    name = fields.Char(string="Document", required=True)
    printer_id = fields.Many2one(comodel_name='skybox.printer', string="Imprimante",
                                 required=True, index=True, ondelete='cascade')
    order_id = fields.Many2one(comodel_name='skybox.preparation.order',
                               string="Ordre", index=True, ondelete='set null')
    pdf = fields.Binary(string="PDF", attachment=True, required=True)
    filename = fields.Char(string="Fichier")
    state = fields.Selection(
        selection=[('pending', "A imprimer"), ('printing', "Envoye a l'agent"),
                   ('done', "Imprime"), ('error', "Erreur")],
        string="Statut", default='pending', required=True, index=True)
    attempts = fields.Integer(string="Tentatives", readonly=True)
    claimed_at = fields.Datetime(string="Pris par l'agent le", readonly=True)
    done_at = fields.Datetime(string="Imprime le", readonly=True)
    message = fields.Char(string="Message", readonly=True)
    requested_by = fields.Many2one(comodel_name='res.users', string="Demande par",
                                   default=lambda self: self.env.user, readonly=True)

    def action_retry(self):
        self.write({'state': 'pending', 'message': False, 'attempts': 0})

    def _claim(self, printer, limit=10):
        """Jobs a imprimer pour l'agent de `printer` (marques "Envoye")."""
        now = fields.Datetime.now()
        stale = now - timedelta(minutes=CLAIM_TIMEOUT_MINUTES)
        jobs = self.sudo().search([
            ('printer_id', '=', printer.id),
            '|', ('state', '=', 'pending'),
            '&', ('state', '=', 'printing'), ('claimed_at', '<', stale),
        ], order='id', limit=limit)
        # Trop d'essais sans confirmation : erreur, on n'insiste plus.
        dead = jobs.filtered(lambda j: j.attempts >= MAX_ATTEMPTS)
        dead.write({'state': 'error',
                    'message': "Pas de confirmation de l'agent apres %s essais." % MAX_ATTEMPTS})
        jobs -= dead
        for job in jobs:
            job.write({'state': 'printing', 'claimed_at': now,
                       'attempts': job.attempts + 1})
        return jobs


class ResUsers(models.Model):
    _inherit = 'res.users'

    skybox_printer_id = fields.Many2one(
        comodel_name='skybox.printer', string="Imprimante d'etiquettes",
        help="Imprimante du poste d'emballage de ce packer.")


class SkyboxPreparationOrder(models.Model):
    _inherit = 'skybox.preparation.order'

    print_job_ids = fields.One2many(comodel_name='skybox.print.job',
                                    inverse_name='order_id', string="Impressions")

    # _print_label (etiquette -> imprimante du packer) : voir
    # skybox.express.shipment.mixin (express.py), commun a l'ordre et au colis.

    def action_print_label(self):
        """Reimprime les etiquettes Express : une par colis (ou l'etiquette
        unique d'un ancien ordre envoye en un seul carton)."""
        # Anti double-clic : apres "Envoyer a Express", le bouton "Imprimer
        # l'etiquette" apparait a la meme place ; un 2e clic ne doit pas
        # reimprimer une etiquette qui vient de partir a l'imprimante.
        recent = fields.Datetime.now() - timedelta(seconds=REPRINT_DELAY_SECONDS)
        for order in self:
            if order.print_job_ids.filtered(
                    lambda j: j.create_date >= recent and j.state != 'error'):
                self.env.user._bus_send('simple_notification', {
                    'title': "Impression",
                    'message': "%s : l'etiquette vient deja d'etre envoyee a "
                               "l'imprimante." % order.name,
                    'type': 'info',
                })
                continue
            if order._express_legacy_sent():
                # Une etiquette = un colis : jamais l'etiquette unique d'un
                # ancien envoi qui couvre plusieurs colis.
                order._express_check_one_label_per_parcel()
                shipments = order
            else:
                shipments = order._express_boxes().filtered('express_tracking_number')
            if not shipments:
                raise UserError("Pas d'expedition Express pour l'ordre %s : %s"
                                % (order.name, order.express_message or ''))
            for shipment in shipments:
                if not shipment._express_label_ready():
                    raise UserError("Pas d'etiquette Express pour %s : %s" % (
                        shipment.express_tracking_number,
                        shipment.express_message or ''))
            for shipment in shipments:
                if not shipment._print_label():
                    raise UserError("Aucune imprimante d'etiquettes configuree "
                                    "(Configuration > Imprimantes).")
        return True
