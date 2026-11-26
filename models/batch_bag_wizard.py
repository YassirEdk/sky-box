# -*- coding: utf-8 -*-
from odoo import fields, models
from odoo.exceptions import UserError


class SkyboxBatchBagWizard(models.TransientModel):
    """Batch (vague de picking) : met ses colis dans un bag (ex. PICKING-01).
    Le bag est ecrit sur les colis du batch et sur ceux des ordres Skybox
    sources ; l'emplacement actuel du colis devient "Bag <nom>" une fois
    preleve, et l'historique de chaque reception garde le deplacement."""
    _name = 'skybox.batch.bag.wizard'
    _description = "Mettre les colis d'un batch dans un bag"

    order_id = fields.Many2one(
        comodel_name='skybox.preparation.order', string="Batch",
        required=True, readonly=True)
    bag_id = fields.Many2one(
        comodel_name='stock.quant.package', string="Bag", required=True)
    line_count = fields.Integer(string="Colis", readonly=True)

    def action_confirm(self):
        self.ensure_one()
        lines = self.order_id._batch_bag_lines()
        if not lines:
            raise UserError("Aucun colis a mettre dans un bag dans %s."
                            % self.order_id.name)
        bag = self.bag_id
        vals = {'bag_id': bag.id, 'current_bag_code': bag.name}
        lines.write(vals)
        # Le bag compte ses colis par les lignes des ordres Skybox sources.
        lines.mapped('source_line_id').write(dict(vals, picking_bag_id=bag.id))

        Picking = self.env['stock.picking'].sudo()
        note = "Batch %s : mis dans le bag %s" % (self.order_id.name, bag.name)
        for line in lines:
            tracking = line.tracking_number or line.parcel_id.tracking_number
            picking = line.parcel_id.picking_id or (Picking.search([
                ('picking_type_code', '=', 'incoming'),
                ('tracking_number', '=ilike', tracking),
                ('state', '!=', 'cancel'),
            ], limit=1) if tracking else Picking)
            picking._log_history('moved', bag=bag, note=note)
        self.order_id.message_post(body="%s colis mis dans le bag %s : %s" % (
            len(lines), bag.name,
            ", ".join(t for t in lines.mapped('tracking_number') if t)))
        return {'type': 'ir.actions.act_window_close'}


class SkyboxPreparationOrder(models.Model):
    _inherit = 'skybox.preparation.order'

    def _batch_bag_lines(self):
        """Colis du batch a mettre dans le bag (pas les manquants)."""
        self.ensure_one()
        return self.line_ids.filtered(lambda l: l.pick_state != 'MISSING')

    def action_batch_put_in_bag(self):
        self.ensure_one()
        if not self.is_batch:
            raise UserError("Seul un batch se met dans un bag.")
        lines = self._batch_bag_lines()
        return {
            'type': 'ir.actions.act_window',
            'name': "Mettre les colis dans un bag",
            'res_model': 'skybox.batch.bag.wizard',
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_order_id': self.id,
                'default_line_count': len(lines),
                'default_bag_id': lines.mapped('bag_id')[:1].id,
            },
        }
