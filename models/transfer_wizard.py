# -*- coding: utf-8 -*-
from odoo import _, fields, models
from odoo.exceptions import UserError


class SkyboxTransferWizard(models.TransientModel):
    _name = 'skybox.transfer.wizard'
    _description = "Transfer the reception to a new location"

    picking_id = fields.Many2one(
        comodel_name='stock.picking', string="Reception", required=True,
    )
    current_location_id = fields.Many2one(
        comodel_name='stock.location', string="Current location",
        readonly=True,
    )
    new_location_id = fields.Many2one(
        comodel_name='stock.location', string="New location",
        required=True,
    )

    def action_confirm(self):
        """Deplace la reception vers le nouvel emplacement et journalise."""
        self.ensure_one()
        old_location = self.picking_id.location_dest_id
        if self.new_location_id == old_location:
            raise UserError(_("The new location is the same as the current one."))
        self.picking_id.location_dest_id = self.new_location_id
        self.picking_id._skybox_movement(
            'LOCATION_TRANSFER', self.new_location_id._skybox_position(),
            old_location._skybox_position() if old_location else None)
        self.picking_id._log_history(
            'moved', location=self.new_location_id,
            note="De %s vers %s" % (
                old_location.display_name or '/',
                self.new_location_id.display_name),
        )
        return {'type': 'ir.actions.act_window_close'}
