# -*- coding: utf-8 -*-
import logging
import re

from odoo import api, fields, models
from odoo.exceptions import AccessError

_logger = logging.getLogger(__name__)


class SkyboxBagType(models.Model):
    _name = 'skybox.bag.type'
    _description = "Bag type"
    _order = 'sequence, name'

    name = fields.Char(string="Name", required=True)
    code = fields.Char(string="Code")
    description = fields.Text(string="Description")
    sequence = fields.Integer(string="Sequence", default=10)
    active = fields.Boolean(string="Active", default=True)
    bag_count = fields.Integer(string="Bags", compute='_compute_bag_count')

    _sql_constraints = [
        ('name_uniq', 'unique(name)', "This bag type already exists."),
    ]

    def _compute_bag_count(self):
        Package = self.env['stock.quant.package']
        data = Package._read_group(
            [('skybox_bag_type_id', 'in', self.ids)],
            groupby=['skybox_bag_type_id'], aggregates=['__count'])
        counts = {bag_type.id: count for bag_type, count in data}
        for bag_type in self:
            bag_type.bag_count = counts.get(bag_type.id, 0)

    @api.model
    def _skybox_reset_bags(self, per_type=3, force=False):
        """A lancer une fois (odoo shell) : supprime les bags puis cree
        `per_type` bags par type de bag actif, nommes <code du type>-01,
        -02, ... (code, ou nom du type sans espaces, en majuscules).

        Bag encore utilise (ouvert, colis dedans, stock) : garde, sauf
        force=True. Bag que la base refuse de supprimer (mouvements de stock
        passes) : garde. Les liens vers un bag supprime (receptions,
        prealertes, colis, historique) sont vides ; les codes de bag texte
        restent. Retourne (supprimes, gardes [(nom, raison)], crees)."""
        Package = self.env['stock.quant.package']
        deleted, kept, created = [], [], []
        for bag in Package.search([]):
            name = bag.name
            in_use = (bag.skybox_open_state != 'closed'
                      or bag.skybox_order_ids or bag.quant_ids)
            if in_use and not force:
                kept.append((name, "en cours d'utilisation"))
                continue
            try:
                with self.env.cr.savepoint():
                    bag.unlink()
                deleted.append(name)
            except Exception as e:  # noqa: BLE001
                kept.append((name, str(e).strip().splitlines()[0][:200]))
        for bag_type in self.search([]):
            prefix = re.sub(r'\s+', '-', (bag_type.code or bag_type.name).strip()).upper()
            for index in range(1, per_type + 1):
                name = "%s-%02d" % (prefix, index)
                if Package.search_count([('name', '=ilike', name)]):
                    kept.append((name, "existe deja"))
                    continue
                Package.create({'name': name, 'skybox_bag_type_id': bag_type.id})
                created.append(name)
        _logger.info("Reset des bags : %s supprimes, %s gardes, %s crees",
                     len(deleted), len(kept), len(created))
        return deleted, kept, created

    def action_skybox_reset_bags(self):
        """Bouton (Admin Skybox) de la liste des types de bag. Les lignes
        selectionnees sont ignorees : tous les types actifs sont traites."""
        if not self.env.user.has_group('skybox_custom.group_skybox_admin'):
            raise AccessError("Reserve aux administrateurs Shiplik.")
        deleted, kept, created = self.sudo()._skybox_reset_bags()
        lines = ["%s bag(s) supprime(s), %s cree(s) : %s." % (
            len(deleted), len(created), ", ".join(created) or "-")]
        if kept:
            lines.append("Gardes : %s" % ", ".join(
                "%s (%s)" % (name, reason) for name, reason in kept))
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': "Bags reinitialises",
                'message': "\n".join(lines),
                'type': 'warning' if kept else 'success',
                'sticky': True,
                'next': {'type': 'ir.actions.client', 'tag': 'soft_reload'},
            },
        }

    def action_view_bags(self):
        """Ouvre la liste des bags de ce type."""
        self.ensure_one()
        return {
            'type': 'ir.actions.act_window',
            'name': "Bags - %s" % self.name,
            'res_model': 'stock.quant.package',
            'view_mode': 'list,form',
            'domain': [('skybox_bag_type_id', '=', self.id)],
            'context': {'default_skybox_bag_type_id': self.id},
        }
