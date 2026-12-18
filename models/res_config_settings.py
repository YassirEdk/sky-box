# -*- coding: utf-8 -*-
from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.addons.base.models.res_partner import _tz_get

from .skybox_event import DEFAULT_TIMEZONE, TIMEZONE_PARAM


class ResConfigSettings(models.TransientModel):
    _inherit = 'res.config.settings'

    skybox_picker_reassign_delay = fields.Integer(
        string="Reassignment delay (minutes)",
        config_parameter='skybox.picker_reassign_delay', default=60,
        help="When a picker logs out (or stays inactive), his ongoing orders are kept for him during this delay. After this delay, they are reassigned to the other connected pickers. 0 = immediately.")

    skybox_batch_size = fields.Integer(
        string="Parcels per batch",
        config_parameter='skybox.batch_size', default=10,
        help="Number of parcels automatically grouped in a batch (picking wave) as soon as enough ready parcels accumulate. 0 = no automatic creation (batches created by hand).")

    skybox_stock_alert_days = fields.Integer(
        string="Old parcels alert (days)",
        config_parameter='skybox.stock_alert_days', default=25,
        help="Stock menu: a red badge on each zone shows the number of parcels in stock for at least this number of days.")

    skybox_stock_warn_days = fields.Integer(
        string="Watch from (days)",
        config_parameter='skybox.stock_warn_days', default=7,
        help="Stock menu: a parcel becomes \"to watch\" (orange) after this number of days in stock.")
    skybox_stock_old_days = fields.Integer(
        string="Old from (days)",
        config_parameter='skybox.stock_old_days', default=30,
        help="Stock menu: a parcel becomes \"old\" (red) after this number of days in stock.")
    skybox_carton_label_address = fields.Char(
        string="Carton label address",
        config_parameter='skybox.carton_label_address',
        help="Shipping address printed on every carton label (one line per part, separated by commas or new lines).")

    @api.constrains('skybox_stock_warn_days', 'skybox_stock_old_days')
    def _check_skybox_stock_age_days(self):
        for settings in self:
            if settings.skybox_stock_warn_days < 1:
                raise ValidationError("\"A surveiller\" doit etre d'au moins 1 jour.")
            if settings.skybox_stock_old_days <= settings.skybox_stock_warn_days:
                raise ValidationError(
                    "\"Ancien\" doit etre superieur a \"A surveiller\" (en jours).")

    skybox_warehouse_code = fields.Char(
        string="Warehouse code",
        config_parameter='skybox.warehouse_code',
        help="Warehouse code sent in the warehouseCode field of calls to Shiplik (e.g. WH-2026-00002). Set once here for the whole integration.")

    skybox_timezone = fields.Selection(
        selection=_tz_get, string="Time zone",
        config_parameter=TIMEZONE_PARAM, default=DEFAULT_TIMEZONE,
        help="Working time: all Odoo dates are shown in this time zone, whatever the computer's time zone, and dates sent to Shiplik carry its offset (Shiplik converts them to UTC).")

    # Zones envoyees a Skybox dans les mouvements d'entrepot.
    skybox_zone_picking = fields.Char(
        string="Picking zone", config_parameter='skybox.zone_picking', default='PICK')
    skybox_zone_packing = fields.Char(
        string="Packing zone", config_parameter='skybox.zone_packing', default='PACK')
    skybox_zone_staging = fields.Char(
        string="Dock zone", config_parameter='skybox.zone_staging', default='QUAI')
    skybox_zone_dispatch = fields.Char(
        string="Exit zone", config_parameter='skybox.zone_dispatch', default='SORTIE')
    skybox_zone_exception = fields.Char(
        string="Isolation zone", config_parameter='skybox.zone_exception',
        default='ISOLEMENT')

    # Transporteur Express (creation des expeditions au packing).
    skybox_express_url = fields.Char(
        string="Express API URL", config_parameter='skybox.express_url',
        default='https://medactisexpress.com/api-express',
        help="Base address of the Express API (without /shipments/create).")
    skybox_express_api_key = fields.Char(
        string="Express API key", config_parameter='skybox.express_api_key',
        help="Sent in the X-API-KEY header (client.secret format).")
    skybox_express_currency = fields.Char(
        string="Default currency", config_parameter='skybox.express_currency',
        default='MAD',
        help="Currency sent if the parcel items have none.")
    skybox_express_sender_name = fields.Char(
        string="Name", config_parameter='skybox.express_sender_name')
    skybox_express_sender_phone = fields.Char(
        string="Phone", config_parameter='skybox.express_sender_phone')
    skybox_express_sender_email = fields.Char(
        string="Email", config_parameter='skybox.express_sender_email')
    skybox_express_sender_address = fields.Char(
        string="Address", config_parameter='skybox.express_sender_address')
    skybox_express_sender_city = fields.Char(
        string="City", config_parameter='skybox.express_sender_city')
    skybox_express_sender_state = fields.Char(
        string="Region", config_parameter='skybox.express_sender_state')
    skybox_express_sender_country = fields.Char(
        string="Country", config_parameter='skybox.express_sender_country',
        default='Morocco')
    skybox_express_sender_zip = fields.Char(
        string="Postal code", config_parameter='skybox.express_sender_zip')
