# -*- coding: utf-8 -*-
"""Emballage carton -> bags -> colis (app mobile).

Flux : nouveau carton (code CTN-xxxxx genere) -> ouverture d'un bag dans le
carton -> scan des colis du bag (etiquette Express imprimee, colis ajoute au
carton) -> fermeture du bag -> autre bag... -> fermeture du carton (poids
calcule automatiquement, envoi au backoffice).
Un carton contient plusieurs bags ; un seul bag ouvert a la fois par carton.
Les colis d'un meme bag peuvent partir dans plusieurs cartons."""
import base64
import io

from odoo import api, fields, models


class SkyboxCartonBag(models.Model):
    """Passage d'un bag dans un carton (ouvert -> ferme)."""
    _name = 'skybox.carton.bag'
    _description = "Bag packed in a carton"
    _rec_name = 'bag_id'
    _order = 'id'

    carton_id = fields.Many2one('skybox.expedition.carton', string="Carton",
                                required=True, index=True, ondelete='cascade')
    bag_id = fields.Many2one('stock.quant.package', string="Bag",
                             index=True, ondelete='set null')
    state = fields.Selection([('open', "Open"), ('closed', "Closed")],
                             string="Status", default='open', required=True)
    user_id = fields.Many2one('res.users', string="Agent",
                              default=lambda self: self.env.user)
    open_date = fields.Datetime(string="Opened on", default=fields.Datetime.now)
    close_date = fields.Datetime(string="Closed on")
    line_ids = fields.One2many('skybox.preparation.order.line', 'carton_bag_id',
                               string="Packed parcels")
    scanned_count = fields.Integer(string="Scanned parcels",
                                   compute='_compute_scanned_count')
    remaining_at_close = fields.Integer(
        string="Left in the bag",
        help="Bag parcels not scanned at closing (forced closing).")
    forced = fields.Boolean(string="Forced closing")

    @api.depends('line_ids')
    def _compute_scanned_count(self):
        for rec in self:
            rec.scanned_count = len(rec.line_ids)


class SkyboxExpeditionCarton(models.Model):
    _inherit = 'skybox.expedition.carton'

    bag_session_ids = fields.One2many('skybox.carton.bag', 'carton_id',
                                      string="Carton bags")

    def _carton_label_pdf(self):
        """Etiquette 10x15 du carton : Shiplik, code carton + code-barres,
        nombre de colis, adresse d'expedition (Parametres)."""
        self.ensure_one()
        from reportlab.graphics.barcode import code128
        from reportlab.lib.units import mm
        from reportlab.lib.utils import simpleSplit
        from reportlab.pdfgen import canvas
        width, height = 100 * mm, 150 * mm
        buf = io.BytesIO()
        page = canvas.Canvas(buf, pagesize=(width, height))
        page.setLineWidth(2)
        page.rect(4 * mm, 4 * mm, width - 8 * mm, height - 8 * mm)
        # Nom
        page.setFont('Helvetica-Bold', 30)
        page.drawCentredString(width / 2, height - 22 * mm, "Shiplik")
        page.setLineWidth(1)
        page.line(4 * mm, height - 28 * mm, width - 4 * mm, height - 28 * mm)
        # Code-barres + code carton
        barcode = code128.Code128(self.name, barHeight=22 * mm, barWidth=0.5 * mm)
        if barcode.width > width - 14 * mm:
            barcode = code128.Code128(self.name, barHeight=22 * mm,
                                      barWidth=0.5 * mm * (width - 14 * mm) / barcode.width)
        barcode.drawOn(page, (width - barcode.width) / 2, height - 56 * mm)
        page.setFont('Helvetica-Bold', 20)
        page.drawCentredString(width / 2, height - 65 * mm, self.name)
        # Nombre de colis
        page.line(4 * mm, height - 71 * mm, width - 4 * mm, height - 71 * mm)
        page.setFont('Helvetica', 12)
        page.drawCentredString(width / 2, height - 79 * mm, "Colis")
        page.setFont('Helvetica-Bold', 28)
        page.drawCentredString(width / 2, height - 91 * mm, str(self.parcel_count))
        page.line(4 * mm, height - 96 * mm, width - 4 * mm, height - 96 * mm)
        # Adresse d'expedition
        page.setFont('Helvetica', 10)
        page.drawString(8 * mm, height - 103 * mm, "Adresse d'expédition :")
        address = self.env['ir.config_parameter'].sudo().get_param(
            'skybox.carton_label_address') or ''
        parts = [p.strip() for p in address.replace(',', '\n').split('\n') if p.strip()]
        y = height - 110 * mm
        page.setFont('Helvetica-Bold', 11)
        for part in parts:
            for line in simpleSplit(part, 'Helvetica-Bold', 11, width - 16 * mm):
                if y < 8 * mm:
                    break
                page.drawString(8 * mm, y, line)
                y -= 5 * mm
        page.showPage()
        page.save()
        return buf.getvalue()

    def _print_carton_label(self, user=None):
        """Etiquette du carton -> imprimante de l'agent (comme les etiquettes
        Express). Deja en attente sur cette imprimante : pas de 2e copie."""
        self.ensure_one()
        user = user or self.env.user
        printer = self.env['skybox.printer'].sudo()._for_user(user)
        if not printer:
            return False
        Job = self.env['skybox.print.job'].sudo()
        name = "Carton %s" % self.name
        waiting = Job.search([('printer_id', '=', printer.id), ('name', '=', name),
                              ('state', 'in', ('pending', 'printing'))], limit=1)
        if waiting:
            return waiting
        return Job.create({
            'name': name,
            'printer_id': printer.id,
            'pdf': base64.b64encode(self._carton_label_pdf()),
            'filename': 'carton_%s.pdf' % self.name,
            'requested_by': user.id,
        })

    def _current_bag_session(self):
        self.ensure_one()
        return self.bag_session_ids.filtered(lambda s: s.state == 'open')[:1]

    @api.model
    def _new_code(self):
        """Code carton genere : CTN-00042 (jamais un code deja utilise)."""
        Seq = self.env['ir.sequence'].sudo()
        for _i in range(50):
            code = Seq.next_by_code('skybox.expedition.carton')
            if not code:
                break
            if not self.search_count([('name', '=ilike', code)]):
                return code
        raise ValueError("Sequence des codes carton indisponible.")

    def _auto_weight(self):
        """Poids du carton = somme des poids des colis (poids de la ligne,
        sinon poids reel / taxable du colis traite par Skybox)."""
        self.ensure_one()
        return round(sum(
            l.weight or l.parcel_id.actual_weight or l.parcel_id.chargeable_weight or 0.0
            for l in self.line_ids), 3)


class SkyboxPreparationOrderLine(models.Model):
    _inherit = 'skybox.preparation.order.line'

    carton_bag_id = fields.Many2one(
        'skybox.carton.bag', string="Packing bag", index=True, copy=False,
        ondelete='set null', readonly=True,
        help="Bag the parcel was scanned from into its carton.")
