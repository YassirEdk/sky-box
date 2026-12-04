# -*- coding: utf-8 -*-
"""Roles Skybox : passage de la chaine (Admin > Manager > Agent > Picker >
Packer) a des cases a cocher independantes.

Avec l'ancienne chaine, un Agent avait aussi Picker et Packer en base.
Chaque utilisateur garde uniquement son role d'avant (le plus haut) ; les
autres cases sont decochees. Admin implique toujours tous les roles.
"""
import logging

from odoo import SUPERUSER_ID, api

_logger = logging.getLogger(__name__)

ROLES = ('admin', 'manager', 'agent', 'picker', 'packer')


def migrate(cr, version):
    if not version:
        return
    env = api.Environment(cr, SUPERUSER_ID, {'active_test': False})
    groups = {r: env.ref('skybox_custom.group_skybox_%s' % r, raise_if_not_found=False)
              for r in ROLES}
    if not all(groups.values()):
        return
    all_groups = env['res.groups'].browse([g.id for g in groups.values()])
    users = env['res.users'].search([('groups_id', 'in', all_groups.ids)])
    for user in users:
        roles = [r for r in ROLES if groups[r] in user.groups_id]
        top = roles[0]
        if top == 'admin':
            continue  # Admin implique tous les roles
        drop = [groups[r].id for r in roles[1:]]
        if drop:
            user.write({'groups_id': [(3, gid) for gid in drop]})
        _logger.info("Skybox roles : %s garde %s (retire : %s)",
                     user.login, top, ", ".join(roles[1:]) or "-")
