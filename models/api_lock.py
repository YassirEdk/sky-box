# -*- coding: utf-8 -*-
"""Verrous applicatifs des API (meme colis, meme agent, meme eventId).

Odoo travaille en REPEATABLE READ : une requete qui attend un verrou garde
son ancienne photo de la base et ne verrait pas, une fois le verrou obtenu,
ce que la premiere requete vient d'enregistrer. On passe donc par un
INSERT ... ON CONFLICT DO UPDATE sur une ligne par ressource :
  - pas de concurrence : la ligne est creee / mise a jour, rien ne change ;
  - deux requetes simultanees : la seconde attend le commit de la premiere,
    puis PostgreSQL leve une erreur de serialisation. Odoo rejoue alors la
    requete avec une photo a jour (elle voit le doublon, le bag ouvert...).
"""
from datetime import timedelta

from odoo import api, fields, models

KEEP_DAYS = 2


class SkyboxApiLock(models.Model):
    _name = 'skybox.api.lock'
    _description = "Verrou API Skybox"
    _log_access = False

    name = fields.Char(required=True, index=True)
    touched_at = fields.Datetime()

    _sql_constraints = [
        ('name_uniq', 'unique(name)', "Verrou deja present."),
    ]

    @api.model
    def _acquire(self, *parts):
        key = ":".join(str(p) for p in parts)[:255]
        self.env.cr.execute("""
            INSERT INTO skybox_api_lock (name, touched_at)
            VALUES (%s, (now() at time zone 'utc'))
            ON CONFLICT (name) DO UPDATE SET touched_at = EXCLUDED.touched_at
        """, [key])

    @api.model
    def _gc(self):
        self.env.cr.execute(
            "DELETE FROM skybox_api_lock WHERE touched_at < %s",
            [fields.Datetime.now() - timedelta(days=KEEP_DAYS)])
