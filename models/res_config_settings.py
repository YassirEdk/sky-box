# -*- coding: utf-8 -*-
from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.addons.base.models.res_partner import _tz_get

from .skybox_event import DEFAULT_TIMEZONE, TIMEZONE_PARAM


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    skybox_picker_reassign_delay = fields.Integer(
        string="Delai de redistribution (minutes)",
        config_parameter='skybox.picker_reassign_delay', default=60,
        help="Quand un picker se deconnecte (ou reste inactif), ses ordres "
             "en cours lui sont gardes pendant ce delai. Passe ce delai, ils "
             "sont redistribues aux autres pickers connectes. 0 = immediat.")

    skybox_batch_size = fields.Integer(
        string="Colis par batch",
        config_parameter='skybox.batch_size', default=10,
        help="Nombre de colis regroupes automatiquement dans un batch (vague "
             "de picking) des qu'assez de colis prets s'accumulent. "
             "0 = pas de creation automatique (batches crees a la main).")

    skybox_stock_alert_days = fields.Integer(
        string="Alerte colis anciens (jours)",
        config_parameter='skybox.stock_alert_days', default=25,
        help="Menu Stock : une pastille rouge sur chaque zone indique le "
             "nombre de colis en stock depuis au moins ce nombre de jours.")

    skybox_stock_warn_days = fields.Integer(
        string="A surveiller a partir de (jours)",
        config_parameter='skybox.stock_warn_days', default=7,
        help="Menu Stock : un colis devient \"a surveiller\" (orange) apres "
             "ce nombre de jours en stock.")
    skybox_stock_old_days = fields.Integer(
        string="Ancien a partir de (jours)",
        config_parameter='skybox.stock_old_days', default=30,
        help="Menu Stock : un colis devient \"ancien\" (rouge) apres ce "
             "nombre de jours en stock.")

    @api.constrains('skybox_stock_warn_days', 'skybox_stock_old_days')
    def _check_skybox_stock_age_days(self):
        for settings in self:
            if settings.skybox_stock_warn_days < 1:
                raise ValidationError("\"A surveiller\" doit etre d'au moins 1 jour.")
            if settings.skybox_stock_old_days <= settings.skybox_stock_warn_days:
                raise ValidationError(
                    "\"Ancien\" doit etre superieur a \"A surveiller\" (en jours).")

    skybox_warehouse_code = fields.Char(
        string="Code entrepot",
        config_parameter='skybox.warehouse_code',
        help="Code entrepot envoye dans le champ warehouseCode des appels "
             "vers Skybox (ex: WH-2026-00002). Defini une seule fois ici pour "
             "toute l'integration.")

    skybox_timezone = fields.Selection(
        selection=_tz_get, string="Fuseau horaire",
        config_parameter=TIMEZONE_PARAM, default=DEFAULT_TIMEZONE,
        help="Heure de travail : toutes les dates d'Odoo s'affichent a cette "
             "heure, quel que soit le fuseau de l'ordinateur, et les dates "
             "envoyees a Skybox partent avec son decalage (Skybox les "
             "convertit en UTC).")

    # Zones envoyees a Skybox dans les mouvements d'entrepot.
    skybox_zone_picking = fields.Char(
        string="Zone de picking", config_parameter='skybox.zone_picking', default='PICK')
    skybox_zone_packing = fields.Char(
        string="Zone d'emballage", config_parameter='skybox.zone_packing', default='PACK')
    skybox_zone_staging = fields.Char(
        string="Zone de quai", config_parameter='skybox.zone_staging', default='QUAI')
    skybox_zone_dispatch = fields.Char(
        string="Zone de sortie", config_parameter='skybox.zone_dispatch', default='SORTIE')
    skybox_zone_exception = fields.Char(
        string="Zone d'isolement", config_parameter='skybox.zone_exception',
        default='ISOLEMENT')

    # Transporteur Express (creation des expeditions au packing).
    skybox_express_url = fields.Char(
        string="URL API Express", config_parameter='skybox.express_url',
        default='https://medactisexpress.com/api-express',
        help="Adresse de base de l'API Express (sans /shipments/create).")
    skybox_express_api_key = fields.Char(
        string="Cle API Express", config_parameter='skybox.express_api_key',
        help="Envoyee dans l'en-tete X-API-KEY (format client.secret).")
    skybox_express_currency = fields.Char(
        string="Devise par defaut", config_parameter='skybox.express_currency',
        default='MAD',
        help="Devise envoyee si les articles du colis n'en ont pas.")
    skybox_express_sender_name = fields.Char(
        string="Nom", config_parameter='skybox.express_sender_name')
    skybox_express_sender_phone = fields.Char(
        string="Telephone", config_parameter='skybox.express_sender_phone')
    skybox_express_sender_email = fields.Char(
        string="Email", config_parameter='skybox.express_sender_email')
    skybox_express_sender_address = fields.Char(
        string="Adresse", config_parameter='skybox.express_sender_address')
    skybox_express_sender_city = fields.Char(
        string="Ville", config_parameter='skybox.express_sender_city')
    skybox_express_sender_state = fields.Char(
        string="Region", config_parameter='skybox.express_sender_state')
    skybox_express_sender_country = fields.Char(
        string="Pays", config_parameter='skybox.express_sender_country',
        default='Morocco')
    skybox_express_sender_zip = fields.Char(
        string="Code postal", config_parameter='skybox.express_sender_zip')
