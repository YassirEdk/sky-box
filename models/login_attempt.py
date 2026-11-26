# -*- coding: utf-8 -*-
from datetime import timedelta

from odoo import api, fields, models


class SkyboxLoginAttempt(models.Model):
    _name = 'skybox.login.attempt'
    _description = "Tentative de connexion API (anti-brute-force)"
    _order = 'id desc'

    # Blocage apres MAX_FAILED echecs, pendant LOCK_MINUTES minutes.
    MAX_FAILED = 5
    LOCK_MINUTES = 15
    # Meme login attaque depuis plusieurs IP : compteur global (ip = '*'),
    # seuil plus haut pour ne pas bloquer un utilisateur qui se trompe.
    ANY_IP = '*'
    MAX_FAILED_ANY_IP = 20

    ip = fields.Char(string="Adresse IP", index=True)
    login = fields.Char(string="Login", index=True)
    failed_count = fields.Integer(string="Echecs", default=0)
    last_attempt = fields.Datetime(string="Derniere tentative")
    locked_until = fields.Datetime(string="Bloque jusqu'a")

    @api.model
    def _get_or_create(self, ip, login):
        rec = self.sudo().search(
            [('ip', '=', ip), ('login', '=', login)], limit=1)
        if not rec:
            rec = self.sudo().create({'ip': ip, 'login': login})
        return rec

    @api.model
    def _locked_seconds(self, ip, login):
        """Retourne le nombre de secondes de blocage restant, ou 0."""
        recs = self.sudo().search(
            [('ip', 'in', [ip, self.ANY_IP]), ('login', '=', login)])
        now = fields.Datetime.now()
        locked = [r.locked_until for r in recs
                  if r.locked_until and r.locked_until > now]
        if locked:
            return int((max(locked) - now).total_seconds())
        return 0

    @api.model
    def _register_failure(self, ip, login):
        for key, limit in ((ip, self.MAX_FAILED),
                           (self.ANY_IP, self.MAX_FAILED_ANY_IP)):
            rec = self._get_or_create(key, login)
            now = fields.Datetime.now()
            # Echecs anciens oublies : seuls comptent ceux des LOCK_MINUTES
            # dernieres minutes (sinon les fautes de frappe s'accumulent).
            recent = rec.last_attempt and \
                now - rec.last_attempt < timedelta(minutes=self.LOCK_MINUTES)
            count = (rec.failed_count if recent else 0) + 1
            vals = {'failed_count': count, 'last_attempt': now}
            if count >= limit:
                vals['locked_until'] = now + timedelta(minutes=self.LOCK_MINUTES)
                vals['failed_count'] = 0
            rec.write(vals)

    @api.model
    def _register_success(self, ip, login):
        rec = self.sudo().search(
            [('ip', 'in', [ip, self.ANY_IP]), ('login', '=', login)])
        if rec:
            rec.write({
                'failed_count': 0,
                'locked_until': False,
                'last_attempt': fields.Datetime.now(),
            })
