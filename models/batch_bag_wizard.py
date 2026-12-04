# -*- coding: utf-8 -*-
from odoo import _, fields, models
from odoo.exceptions import UserError


class SkyboxBatchBagWizard(models.TransientModel):
    """Batch (vague de picking) : met ses colis dans un bag (ex. PICKING-01).
    Le bag est ecrit sur les colis du batch et sur ceux des ordres Skybox
    sources ; l'emplacement actuel du colis devient "Bag <nom>" une fois
    preleve, et l'historique de chaque reception garde le deplacement."""
    _name = 'skybox.batch.bag.wizard'
    _description = "Put the parcels of a batch in a bag"

    order_id = fields.Many2one(
        comodel_name='skybox.preparation.order', string="Batch",
        required=True, readonly=True)
    bag_id = fields.Many2one(
        comodel_name='stock.quant.package', string="Bag", required=True)
    line_count = fields.Integer(string="Parcels", readonly=True)

    def action_confirm(self):
        self.ensure_one()
        lines = self.order_id._batch_bag_lines()
        if not lines:
            raise UserError(_("No parcel to put in a bag in %s.")
                            % self.order_id.name)
        bag = self.bag_id
        self.order_id._put_lines_in_bag(lines, bag)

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

    def _put_lines_in_bag(self, lines, bag):
        """Met les colis `lines` (lignes de ce batch / de cet ordre) dans le bag
        de picking `bag` (bouton Odoo ou scan de l'app). Leve UserError si le
        bag n'est pas de picking / packaging, ou s'il contient encore des
        colis d'un autre batch / ordre pas encore emballes."""
        self.ensure_one()
        # Tous les types de bag sont acceptes (PICKING, PACKAGING, PROCESSING...).
        # Colis Skybox de ce batch / ordre (les lignes de batch sont des copies).
        mine = (self.line_ids.mapped('source_line_id') | self.line_ids) if self.is_batch \
            else self.line_ids
        others = bag.skybox_picking_line_ids.filtered(lambda l: l not in mine)
        if others:
            raise UserError(_("Bag %s still contains %s parcel(s) not packed yet (%s): empty it before reusing it.")
                            % (bag.name, len(others),
                               ", ".join(t for t in others.mapped('tracking_number')[:5] if t)))
        vals = {'bag_id': bag.id, 'current_bag_code': bag.name}
        lines.write(vals)
        # Le bag compte ses colis par les lignes des ordres Skybox sources
        # (ligne elle-meme pour un ordre hors batch).
        sources = lines.mapped('source_line_id') | lines.filtered(lambda l: not l.order_id.is_batch)
        sources.write(dict(vals, picking_bag_id=bag.id))
        return True

    def _batch_bag_lines(self):
        """Colis du batch a mettre dans le bag : pas les manquants, ni ceux
        deja emballes (sortis du batch)."""
        self.ensure_one()
        return self.line_ids.filtered(
            lambda l: l.pick_state != 'MISSING' and not l.batch_left)

    def action_batch_put_in_bag(self):
        self.ensure_one()
        if not self.is_batch:
            raise UserError(_("Only a batch can be put in a bag."))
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
