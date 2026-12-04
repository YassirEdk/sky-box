# -*- coding: utf-8 -*-
import secrets
from datetime import timedelta

from odoo import api, fields, models


class SkyboxAccessToken(models.Model):
    _name = 'skybox.access.token'
    _description = "Access token (mobile app)"
    _order = 'id desc'

    # Duree de vie glissante du jeton (prolongee a chaque utilisation) :
    # 12 h sans appel -> expire. (Le picker reste "connecte" pour
    # l'affectation des ordres seulement s'il a appele l'API depuis moins de
    # PICKER_IDLE_MINUTES, voir preparation_order.py.)
    TTL_MINUTES = 12 * 60
    # Prolongation ecrite au plus une fois par intervalle (voir _validate).
    TOUCH_SECONDS = 30

    token = fields.Char(
        string="Token", required=True, index=True, copy=False, readonly=True,
    )
    user_id = fields.Many2one(
        comodel_name='res.users', string="User",
        required=True, ondelete='cascade', index=True,
    )
    api_key_id = fields.Many2one(
        comodel_name='skybox.api.key', string="Login key",
        ondelete='set null',
    )
    expiry = fields.Datetime(string="Expiration", required=True)
    last_used = fields.Datetime(string="Last used")
    active = fields.Boolean(string="Active", default=True)

    _sql_constraints = [
        ('token_uniq', 'unique(token)', "The token must be unique."),
    ]

    @api.model
    def _issue(self, user, api_key=None):
        """Cree un nouveau jeton d'acces pour l'utilisateur."""
        now = fields.Datetime.now()
        return self.sudo().create({
            'token': secrets.token_urlsafe(48),
            'user_id': user.id,
            'api_key_id': api_key.id if api_key else False,
            'expiry': now + timedelta(minutes=self.TTL_MINUTES),
            'last_used': now,
        })

    @api.model
    def _validate(self, token):
        """Retourne le jeton valide (non expire) et prolonge sa duree de vie,
        ou un recordset vide."""
        if not token:
            return self.browse()
        rec = self.sudo().search([
            ('token', '=', token), ('active', '=', True),
        ], limit=1)
        now = fields.Datetime.now()
        if not rec or (rec.expiry and rec.expiry < now):
            return self.browse()
        # Expiration glissante. Ecriture limitee a une toutes les
        # TOUCH_SECONDS : deux appels simultanes de la meme app ne se
        # disputent plus la ligne du jeton (conflit de serialisation -> Odoo
        # rejoue toute la requete, y compris les appels Express / Skybox).
        if not rec.last_used or now - rec.last_used >= timedelta(seconds=self.TOUCH_SECONDS):
            rec.write({'last_used': now,
                       'expiry': now + timedelta(minutes=self.TTL_MINUTES)})
        return rec

    @api.model
    def _gc_expired(self):
        """Desactive les jetons expires (cron) et journalise la deconnexion
        automatique dans l'historique de connexion."""
        expired = self.sudo().search([('expiry', '<', fields.Datetime.now())])
        Log = self.env['skybox.login.log'].sudo()
        for token in expired:
            Log._log(token.user_id, 'logout', 'mobile',
                     note="Session expiree (inactive depuis plus de %s h)"
                          % (self.TTL_MINUTES // 60), date=token.expiry)
        expired.write({'active': False})
        # Menage des verrous API (meme cron, toutes les minutes).
        self.env['skybox.api.lock'].sudo()._gc()
