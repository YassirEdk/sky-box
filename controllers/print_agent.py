# -*- coding: utf-8 -*-
"""API de l'agent d'impression (agent/skybox_print_agent.py).

L'agent tourne sur le PC relie a l'imprimante et interroge Odoo : c'est lui
qui ouvre la connexion, l'imprimante n'a donc pas besoin d'etre joignable
depuis le serveur. Authentification : en-tete X-Printer-Token.
"""
import json
from datetime import timedelta

from odoo import fields, http
from odoo.http import request

LAST_SEEN_EVERY = 20  # secondes


class SkyboxPrintAgent(http.Controller):

    def _json(self, data, status=200):
        return request.make_json_response(data, status=status)

    def _printer(self):
        token = request.httprequest.headers.get('X-Printer-Token')
        printer = request.env['skybox.printer']._from_token(token)
        now = fields.Datetime.now()
        # L'agent interroge Odoo chaque seconde : "vu le" n'est ecrit que
        # toutes les 20 s (une ecriture en base par appel serait inutile).
        if printer and (not printer.last_seen
                        or now - printer.last_seen > timedelta(seconds=LAST_SEEN_EVERY)):
            printer.sudo().last_seen = now
        return printer

    @http.route('/skybox/print/jobs', type='http', auth='public',
                methods=['GET', 'POST'], csrf=False, save_session=False)
    def jobs(self, **kwargs):
        """Etiquettes a imprimer pour cette imprimante.

        Reponse : {"success": true, "printer": "Poste 1",
                   "jobs": [{"id", "name", "filename", "pdf_base64"}]}
        Chaque job renvoye doit etre confirme avec /skybox/print/jobs/<id>/done,
        sinon il est redonne apres quelques minutes.
        """
        printer = self._printer()
        if not printer:
            return self._json({'success': False, 'error': 'invalid_token'}, 401)
        jobs = request.env['skybox.print.job'].sudo()._claim(printer)
        return self._json({
            'success': True,
            'printer': printer.name,
            # Bouton "Mode test" de l'imprimante : l'agent enregistre les PDF
            # au lieu d'imprimer.
            'test_mode': printer.test_mode,
            'jobs': [{
                'id': job.id,
                'name': job.name,
                'filename': job.filename or 'etiquette_%s.pdf' % job.id,
                'pdf_base64': job.pdf.decode() if isinstance(job.pdf, bytes) else job.pdf,
            } for job in jobs],
        })

    @http.route('/skybox/print/jobs/<int:job_id>/done', type='http', auth='public',
                methods=['POST'], csrf=False, save_session=False)
    def job_done(self, job_id, **kwargs):
        """Resultat de l'impression. Corps JSON : {"success": true, "message": ""}"""
        printer = self._printer()
        if not printer:
            return self._json({'success': False, 'error': 'invalid_token'}, 401)
        job = request.env['skybox.print.job'].sudo().browse(job_id).exists()
        if not job or job.printer_id != printer:
            return self._json({'success': False, 'error': 'job_not_found'}, 404)
        try:
            body = json.loads(request.httprequest.get_data() or b'{}')
        except ValueError:
            body = {}
        ok = body.get('success', True) is not False
        job.write({
            'state': 'done' if ok else 'error',
            'done_at': fields.Datetime.now() if ok else False,
            'message': (body.get('message') or '')[:500] or False,
        })
        return self._json({'success': True, 'id': job.id, 'state': job.state})
