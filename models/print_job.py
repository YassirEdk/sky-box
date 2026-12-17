# -*- coding: utf-8 -*-
"""Impression des etiquettes sur les imprimantes de l'entrepot.

Le serveur ne peut pas joindre une imprimante du reseau local : c'est
l'agent d'impression (agent/skybox_print_agent.py), installe sur le PC
relie a l'imprimante, qui interroge Odoo toutes les 0,5 s :
    GET  /skybox/print/jobs                 -> etiquettes a imprimer
    POST /skybox/print/jobs/<id>/done       -> resultat de l'impression
(en-tete X-Printer-Token : jeton de l'imprimante).
"""
import base64
import io
import secrets
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

# Un job pris par l'agent mais jamais confirme est redonne apres ce delai.
CLAIM_TIMEOUT_MINUTES = 5
MAX_ATTEMPTS = 3
# Une meme etiquette redemandee dans ce delai n'est pas reimprimee (double-clic).
REPRINT_DELAY_SECONDS = 5
# Alerte "agent arrete" : etiquette en attente depuis ce delai sans agent,
# rappel au plus toutes les ALERT_REPEAT_MINUTES.
ALERT_AFTER_SECONDS = 60
ALERT_REPEAT_MINUTES = 30


class SkyboxPrinter(models.Model):
    _name = 'skybox.printer'
    _description = "Label printer"
    _order = 'sequence, name'

    name = fields.Char(string="Name", required=True,
                       help="E.g.: Packing station 1")
    sequence = fields.Integer(default=10)
    active = fields.Boolean(default=True)
    is_default = fields.Boolean(
        string="Default printer",
        help="Receives the labels of packers without an assigned printer.")
    test_mode = fields.Boolean(
        string="Test mode",
        help="The agent does not print: it saves the PDFs in a folder of the PC (etiquettes_test). To check the chain without a printer.")
    token = fields.Char(string="Agent token", readonly=True, copy=False,
                        groups='base.group_system')
    user_ids = fields.One2many(
        comodel_name='res.users', inverse_name='skybox_printer_id',
        string="Packers")
    last_seen = fields.Datetime(string="Agent last seen", readonly=True)
    agent_online = fields.Boolean(string="Agent connected",
                                  compute='_compute_agent_online')
    job_ids = fields.One2many(comodel_name='skybox.print.job',
                              inverse_name='printer_id', string="Prints")
    pending_count = fields.Integer(string="Pending",
                                   compute='_compute_pending_count')
    alert_sent_at = fields.Datetime(string="Last stopped-agent alert", readonly=True)

    def _status_dict(self):
        """Etat de l'imprimante pour l'app (scan du packer)."""
        self.ensure_one()
        data = {'name': self.name, 'online': self.agent_online,
                'pending': self.pending_count,
                'last_seen': fields.Datetime.to_string(self.last_seen) if self.last_seen else None}
        if not self.agent_online:
            data['warning'] = ("Imprimante %s hors ligne : l'agent d'impression du PC "
                               "ne repond pas, l'etiquette attend (elle sortira des que "
                               "l'agent redemarre)." % self.name)
        return data

    @api.model
    def _cron_check_agents(self):
        """Etiquettes en attente et agent arrete : notification (en haut a
        droite, persistante) aux managers / admins Skybox, toutes les
        ALERT_REPEAT_MINUTES au plus."""
        now = fields.Datetime.now()
        old = now - timedelta(seconds=ALERT_AFTER_SECONDS)
        repeat = now - timedelta(minutes=ALERT_REPEAT_MINUTES)
        groups = [self.env.ref(x, raise_if_not_found=False) for x in
                  ('skybox_custom.group_skybox_manager', 'skybox_custom.group_skybox_admin')]
        users = self.env['res.users'].sudo()
        for group in groups:
            if group:
                users |= group.users
        for printer in self.sudo().search([]):
            if printer.agent_online:
                if printer.alert_sent_at:
                    printer.alert_sent_at = False
                continue
            waiting = self.env['skybox.print.job'].sudo().search_count([
                ('printer_id', '=', printer.id), ('state', '=', 'pending'),
                ('create_date', '<', old)])
            if not waiting or (printer.alert_sent_at and printer.alert_sent_at > repeat):
                continue
            message = ("%s etiquette(s) en attente sur %s : l'agent d'impression ne "
                       "repond plus (vu le %s). Verifiez le PC de l'imprimante." % (
                           waiting, printer.name,
                           fields.Datetime.to_string(printer.last_seen) if printer.last_seen else 'jamais'))
            for user in users:
                user._bus_send('simple_notification', {
                    'title': "Imprimante hors ligne", 'message': message,
                    'type': 'danger', 'sticky': True})
            printer.alert_sent_at = now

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
    _description = "Label to print"
    _order = 'id desc'

    name = fields.Char(string="Document", required=True)
    printer_id = fields.Many2one(comodel_name='skybox.printer', string="Printer",
                                 required=True, index=True, ondelete='cascade')
    order_id = fields.Many2one(comodel_name='skybox.preparation.order',
                               string="Order", index=True, ondelete='set null')
    pdf = fields.Binary(string="PDF", attachment=True, required=True)
    filename = fields.Char(string="File")
    state = fields.Selection(
        selection=[('pending', "To print"), ('printing', "Sent to the agent"),
                   ('done', "Printed"), ('error', "Error")],
        string="Status", default='pending', required=True, index=True)
    attempts = fields.Integer(string="Attempts", readonly=True)
    claimed_at = fields.Datetime(string="Taken by the agent on", readonly=True)
    done_at = fields.Datetime(string="Printed on", readonly=True)
    message = fields.Char(string="Message", readonly=True)
    requested_by = fields.Many2one(comodel_name='res.users', string="Requested by",
                                   default=lambda self: self.env.user, readonly=True)
    express_tracking_number = fields.Char(
        string="Express tracking", compute='_compute_label_refs', store=True, index=True)
    skybill_number = fields.Char(
        string="Skybill", compute='_compute_label_refs', store=True, index=True)

    @api.depends('filename', 'name', 'order_id')
    def _compute_label_refs(self):
        """Suivi Express de l'etiquette (nom du fichier "etiquette_<suivi>.pdf",
        sinon "Etiquette <suivi>") et Skybill du colis correspondant."""
        for job in self:
            tracking = False
            filename = job.filename or ''
            if filename.startswith('etiquette_') and filename.endswith('.pdf'):
                tracking = filename[len('etiquette_'):-len('.pdf')]
            elif (job.name or '').startswith('Etiquette '):
                tracking = job.name.split()[1] if len(job.name.split()) > 1 else False
            skybill = False
            order = job.order_id
            if tracking and order:
                lines = order.line_ids.filtered(
                    lambda l: l.express_tracking_number == tracking)
                if len(lines) == 1:
                    skybill = lines._express_pkg_sn()
                elif lines:
                    skybill = lines[0]._express_ship_sn()
                else:
                    skybill = order.skybill_number
            job.express_tracking_number = tracking
            job.skybill_number = skybill or False

    def action_preview_label(self):
        """Apercu de l'etiquette (PDF) dans une fenetre."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': self.express_tracking_number or self.name,
            'res_model': self._name,
            'res_id': self.id,
            'view_mode': 'form',
            'views': [(self.env.ref('skybox_custom.view_skybox_print_job_preview').id, 'form')],
            'target': 'new',
        }

    def action_retry(self):
        """Reimprimer. Job deja imprime : nouveau job (l'agent ne reimprime
        jamais un job qu'il a deja imprime, protection contre les doubles
        etiquettes). Job en erreur / en attente : simplement renvoye."""
        printed = self.filtered(lambda j: j.state == 'done')
        for job in printed:
            job.copy({'state': 'pending', 'message': False, 'attempts': 0,
                      'claimed_at': False, 'done_at': False,
                      'requested_by': self.env.user.id})
        (self - printed).write({'state': 'pending', 'message': False, 'attempts': 0})
        return True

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
        comodel_name='skybox.printer', string="Label printer",
        help="Printer of this packer's packing station.")


class SkyboxPreparationOrder(models.Model):
    _inherit = 'skybox.preparation.order'

    print_job_ids = fields.One2many(comodel_name='skybox.print.job',
                                    inverse_name='order_id', string="Prints")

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
                raise UserError(_("No Express shipment for order %s: %s")
                                % (order.name, order.express_message or ''))
            for shipment in shipments:
                if not shipment._express_label_ready():
                    raise UserError(_("No Express label for %s: %s") % (
                        shipment.express_tracking_number,
                        shipment.express_message or ''))
            for shipment in shipments:
                if not shipment._print_label():
                    raise UserError(_("No label printer configured (Configuration > Printers)."))
        return True
