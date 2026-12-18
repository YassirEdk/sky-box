# -*- coding: utf-8 -*-
from odoo import fields, http
from odoo.exceptions import UserError
from odoo.http import request

from .main import SkyboxLoginController, _lock, _to_id

# Etapes que le picker peut faire depuis l'app (Expedie reste dans Odoo).
STEP_ACTIONS = {
    'picking': 'action_picking',
    'picked': 'action_picked',
    'packed': 'action_packed',
    'ready': 'action_ready',
}
PICK_STATES = ('PICKED', 'MISSING', 'DAMAGED')


def _bag_code(name):
    """Code du bag tel qu'imprime sur l'etiquette : "PROCESSING-01"."""
    return (name or '').strip().upper() or None


def _dt(value):
    return fields.Datetime.to_string(value) if value else None


class SkyboxPickerApi(SkyboxLoginController):
    """Ordres de preparation pour l'app mobile (pickers)."""

    def _order_for(self, user, kwargs):
        """Ordre par id ("order_id") ou nom ("order"), affecte au picker.
        Managers/Admins peuvent ouvrir tous les ordres.
        Retourne (ordre, None) ou (None, erreur)."""
        env = self._agent_env(user)
        Order = env['skybox.preparation.order']
        order_id = kwargs.get('order_id')
        name = (kwargs.get('order') or '').strip()
        if not order_id and not name:
            return None, {'success': False, 'error': 'missing_order'}
        if order_id:
            order_id = _to_id(order_id)
            order = Order.browse(order_id).exists() if order_id else Order
        else:
            order = Order.search(['|', ('name', '=', name),
                                  ('reference', '=', name)], limit=1)
        if not order:
            return None, {'success': False, 'error': 'order_not_found'}
        if (order.agent_id != user
                and not set(self._user_roles(user)) & {'admin', 'manager'}):
            return None, {'success': False, 'error': 'not_your_order'}
        return order, None

    def _order_summary(self, order):
        lines = order.line_ids
        return {
            'order_id': order.id,
            'order': order.name,
            'reference': order.reference,
            'state': order.state,
            'state_label': dict(order._fields['state']._description_selection(order.env))[order.state],
            'priority': order.priority or None,
            'type': order.order_type or None,
            'client': order.partner_id.name or order.ship_to_name or None,
            'suite_number': order.suite_number or None,
            'skybill_number': order.skybill_number or None,
            'total_parcels': order.total_parcels or len(lines),
            'picked_parcels': len(lines.filtered('pick_state')),
            'total_weight': order.total_weight,
            'requested_at': _dt(order.requested_at),
            'has_exception': order.has_exception,
            'sync_state': order.sync_state,
            # Skybox demande l'annulation : etapes et scans bloques.
            'cancel_requested': order._cancel_blocked(),
        }

    def _order_detail(self, order):
        data = self._order_summary(order)
        data.update({
            'instructions': order.instructions or None,
            'warehouse': order.warehouse_id.name or order.warehouse_code or None,
            'package_code': order.package_code or None,
            'ship_to': {
                'name': order.ship_to_name or None,
                'phone': order.ship_to_phone or None,
                'address': order.ship_to_address or None,
                'city': order.ship_to_city or None,
                'country': order.ship_to_country_id.name or None,
            },
            'next_steps': [step for step in STEP_ACTIONS
                           if self._step_allowed(order, step)],
            'lines': [{
                'line_id': line.id,
                'tracking_number': line.tracking_number,
                'skybill_number': line.skybill_number or None,
                'bag': _bag_code(line.bag_id.name or line.current_bag_code),
                'zone': line.zone_code or None,
                'aisle': line.aisle_code or None,
                'rack': line.rack_code or None,
                # Position actuelle : bin si stocke, sinon le code du bag
                # seul (ex. "PROCESSING-01", sans le prefixe "Bag ").
                'current_place': self._line_place(line),
                'location': (line.location_id.complete_name or line.location_code
                             or self._line_place(line)),
                'wh_location': (line.wh_location_id.complete_name
                                or self._line_place(line)),
                'wh_location_id': line.wh_location_id.id or None,
                'wh_bag': _bag_code(line.wh_bag_id.name or line.bag_id.name
                                    or line.current_bag_code),
                'weight': line.weight,
                'fragile': line.fragile,
                'pick_state': line.pick_state or None,
                'parcel_state': line.parcel_state,
            } for line in order.line_ids],
        })
        return data

    def _line_place(self, line):
        """Meme regle que la colonne "Emplacement actuel", mais le bag est
        renvoye par son seul code en majuscules (ex. "PROCESSING-01")."""
        pick_bag = line.bag_id.name or line.current_bag_code
        if line.pick_state == 'PICKED' and pick_bag:
            return _bag_code(pick_bag)
        if line.wh_location_id:
            return line.wh_location_id.complete_name
        return _bag_code(line.wh_bag_id.name or line.current_bag_code)

    def _step_allowed(self, order, step):
        if order.state in ('dispatched', 'cancelled') or order._cancel_blocked():
            return False
        # Un batch (vague de picking) s'arrete a Picked : l'emballage et
        # l'expedition se font ordre par ordre dans le backoffice.
        if order.is_batch and step not in ('picking', 'picked'):
            return False
        ranks = list(STEP_ACTIONS)
        current = ranks.index(order.state) if order.state in ranks else -1
        return ranks.index(step) > current

    @http.route('/skybox/api/orders', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_orders(self, **kwargs):
        """Ordres de preparation en cours du picker connecte, avec leurs
        colis ("lines") et les etapes possibles ("next_steps").
        Les statuts se renvoient ensuite avec POST /skybox/api/order/step.
        Un batch dont tous les colis sont preleves (Picked) n'est plus renvoye.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON (optionnel): {"state": "new"}
        Sert aussi de "heartbeat" : l'appeler chaque minute garde le picker
        dans le cycle d'affectation.
        """
        user, error = self._agent(kwargs, 'picker')
        if error:
            return error
        env = self._agent_env(user)
        domain = env['skybox.preparation.order']._picker_orders_domain(user)
        if kwargs.get('state'):
            domain.append(('state', '=', kwargs['state']))
        orders = env['skybox.preparation.order'].search(domain, order='id')
        return {
            'success': True,
            'count': len(orders),
            'orders': [self._order_detail(o) for o in orders],
        }

    @http.route('/skybox/api/order', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_order(self, **kwargs):
        """Detail d'un ordre et de ses colis a prelever.

        Corps JSON: {"order_id": 12} ou {"order": "PO-0001"}
        """
        user, error = self._agent(kwargs, 'picker')
        if error:
            return error
        order, error = self._order_for(user, kwargs)
        if error:
            return error
        return dict(self._order_detail(order), success=True)

    @http.route('/skybox/api/order/scan', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_order_scan(self, **kwargs):
        """Scan d'un colis de l'ordre pendant le picking.

        Corps JSON: {"order_id": 12, "tracking_number": "...",
                     "pick_state": "PICKED" | "MISSING" | "DAMAGED",
                     "bag": "PICKING-01"}
        Un ordre "Nouveau" passe automatiquement en "Picking".
        "bag" (optionnel) : bag de picking dans lequel le picker met le colis
        (PICKING-xx / PACKAGING-xx) ; il apparait aussitot dans ce bag dans
        Odoo et a l'emballage (/skybox/api/pack/bag).
        """
        user, error = self._agent(kwargs, 'picker')
        if error:
            return error
        order, error = self._order_for(user, kwargs)
        if error:
            return error
        bag = None
        if kwargs.get('bag') or kwargs.get('bag_id'):
            bag, error = self._find_bag(self._agent_env(user), kwargs)
            if error:
                return error
        try:
            with request.env.cr.savepoint():
                line, error = self._scan_line(order, kwargs)
                if error:
                    raise _StepAborted(error)
                if bag and line.pick_state in ('PICKED', 'DAMAGED'):
                    order._put_lines_in_bag(line, bag)
        except _StepAborted as e:
            return e.error
        except UserError as e:
            return {'success': False, 'error': 'bag_refused', 'message': str(e),
                    'bag': bag.name if bag else None}
        # Tous les colis scannes -> l'ordre passe en Picked automatiquement.
        order._autoadvance_picked()
        return dict(self._order_summary(order), success=True,
                    line_id=line.id, tracking_number=line.tracking_number,
                    pick_state=line.pick_state,
                    parcel_state=line.parcel_state,
                    bag=(line.bag_id.name if bag else None))

    @http.route('/skybox/api/order/step', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_order_step(self, **kwargs):
        """Passe un ou plusieurs ordres a l'etape suivante et l'envoie a
        Skybox.

        En-tete: Authorization: Bearer <access_token>  (-> picker de l'action)
        Corps JSON attendu:
            {"orders": [
                {"order_id": 12, "step": "picked",
                 "parcels": [{"tracking_number": "...",
                              "pick_state": "MISSING"}]},
                {"order": "PO-0001", "step": "packed",
                 "package_code": "..."}]}
        (un seul ordre : {"order_id", "step", "package_code"} accepte)
        step : "picking" | "picked" | "packed" | "ready".
        parcels (optionnel, ordre Nouveau ou Picking) : etat de prelevement
        des colis ("PICKED" | "MISSING" | "DAMAGED"), applique avant l'etape ;
        a "picked", les colis non scannes passent en PICKED.
        Chaque ordre est traite seul : en cas d'erreur, rien n'est modifie
        sur cet ordre et les autres continuent.
        L'expedition (transporteur + suivi) se fait dans Odoo.
        """
        user, error = self._agent(kwargs, 'picker')
        if error:
            return error
        items = kwargs.get('orders')
        if items is None:
            order, error = self._order_for(user, kwargs)
            if error:
                return error
            return self._step_order(order, kwargs)
        if not isinstance(items, list) or not items:
            return {'success': False, 'error': 'missing_orders'}

        results = []
        for item in items:
            item = item if isinstance(item, dict) else {}
            order, error = self._order_for(user, item)
            result = error or self._step_order(order, item)
            result.setdefault('order_id', item.get('order_id'))
            result.setdefault('order', item.get('order'))
            results.append(result)
        done = [r for r in results if r['success']]
        return {
            'success': len(done) == len(results),
            'agent': user.name,
            'agent_id': user.id,
            'date': _dt(fields.Datetime.now()),
            'count': len(results),
            'done': len(done),
            'failed': len(results) - len(done),
            'orders': results,
        }

    # ------------------------------------------------------------------
    # Emballage par bag : scan du bag, puis de chaque colis
    # ------------------------------------------------------------------
    def _bag_parcels(self, bag):
        """Colis du bag de picking (PICKING-01...) pour le packer : Skybill a
        scanner, et s'il est deja envoye a Express."""
        parcels = []
        pending = {}
        for line in self._bag_pack_lines(bag).sorted(lambda l: (l.order_id.id, l.id)):
            order = line.order_id
            if order.id not in pending:
                pending[order.id] = order._express_pending_boxes()
            # Ancien envoi unique pour plusieurs colis : pas d'etiquette
            # propre au colis -> pas "envoye" (le scan est refuse et explique).
            sent = (line not in pending[order.id]
                    and not order._express_legacy_multi())
            parcels.append({
                'parcel': line.tracking_number or None,
                'skybill': line._express_pkg_sn() or None,
                'piece': line.express_piece_label or None,
                'order_id': order.id,
                'order': order.name,
                'client': order.partner_id.name or order.ship_to_name or None,
                'order_state': order.state,
                'weight': line.weight,
                'sent': sent,
                'tracking_number': (line.express_tracking_number
                                    or (order.express_tracking_number if sent else None)
                                    or None),
            })
        return parcels

    def _bag_result(self, bag):
        parcels = self._bag_parcels(bag)
        return {
            'bag_id': bag.id,
            'bag': bag.name,
            'count': len(parcels),
            'remaining': len([p for p in parcels if not p['sent']]),
            'parcels': parcels,
        }

    @http.route('/skybox/api/pack/bag', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_pack_bag(self, **kwargs):
        """Packer, etape 1 : scan du bag de picking -> ses colis.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON attendu: {"bag": "PICKING-01"}  (ou {"bag_id": 7})
        Reponse : les colis du bag (Skybill a scanner, ordre, deja envoye a
        Express ou non, numero de suivi). Etape 2 : /skybox/api/pack avec
        {"bag": "PICKING-01", "code": "<Skybill ou tracking du colis>"}.
        """
        user, error = self._agent(kwargs)
        if error:
            return error
        bag, error = self._find_bag(self._agent_env(user), kwargs)
        if error:
            return error
        error = self._pack_bag_error(bag)
        if error:
            return error
        return dict(self._bag_result(bag), success=True)

    def _bag_pack_lines(self, bag):
        """Colis a emballer du bag, quel que soit son type (PICKING,
        PROCESSING...) : colis d'un ordre Skybox en cours qui sont
        - mis dans ce bag au picking (ou preleves en le laissant dedans) ;
        - ou dont la reception est dans ce bag ;
        - ou que Skybox situe dans ce bag (bag de l'ordre).
        Tracking compare sans tenir compte des majuscules. Un ordre pas
        encore picke est refuse au scan (message clair)."""
        Line = bag.env['skybox.preparation.order.line']
        lines = bag.skybox_picking_line_ids
        active = [('order_id.is_batch', '=', False), ('order_id.is_group', '=', False),
                  ('order_id.state', 'not in', ('dispatched', 'cancelled')),
                  ('pick_state', '!=', 'MISSING')]
        trackings = set()
        for t in bag.skybox_order_ids.mapped('tracking_number'):
            if t:
                trackings |= {t, t.strip(), t.strip().upper(), t.strip().lower()}
        place = ['|', ('bag_id', '=', bag.id), ('current_bag_code', '=ilike', bag.name)]
        if trackings:
            place = ['|', ('tracking_number', 'in', list(trackings))] + place
        lines |= Line.search(active + place)
        # Deja emballe / sorti vers un autre bag de picking : plus dans ce bag.
        return lines.filtered(lambda l: not l.picking_bag_id or l.picking_bag_id == bag)

    def _pack_bag_error(self, bag):
        """Rien a emballer dans ce bag -> bag_empty (tous types de bag)."""
        if self._bag_pack_lines(bag):
            return None
        return {'success': False, 'bag': bag.name, 'bag_id': bag.id, 'error': 'bag_empty',
                'message': "Le bag %s ne contient aucun colis a emballer." % bag.name}

    @http.route('/skybox/api/pack', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_pack(self, **kwargs):
        """Packer : scan d'un colis (carton) d'un ordre picke -> expedition
        Express de ce colis + etiquette ; l'ordre passe en Packed quand tous
        ses colis ont une expedition.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON attendu:
            {"code": "<tracking ou Skybill du colis, ou Skybill / n° /
                       reference de l'ordre>",
             "carton_code": "CTN-0001"}
        (ou {"order_id": 12, "carton_code": "..."})
        Un colis scanne : seule son expedition est creee. Code de l'ordre (ou
        order_id) : tous les colis pas encore envoyes. Une expedition et une
        etiquette par colis ; deja envoye : renvoie le meme numero de suivi
        (pas de doublon). En cas d'echec Express, l'ordre reste Picked
        (erreur express_failed) : corriger puis rescanner pour reessayer.
        express.boxes : les colis traites (suivi, etiquette PDF, aussi
        envoyee a l'imprimante du packer) ; express.remaining : les colis
        encore a emballer.
        Avec "bag" (ou "bag_id", bag scanne avant : /skybox/api/pack/bag) :
        le colis doit etre dans ce bag (sinon parcel_not_in_bag) ; la reponse
        contient aussi le bag a jour (bag.parcels, bag.remaining).
        """
        user, error = self._agent(kwargs)
        if error:
            return error
        env = self._agent_env(user)
        Order = env['skybox.preparation.order']
        code = None
        bag = None
        if kwargs.get('bag') or kwargs.get('bag_id'):
            bag, error = self._find_bag(env, kwargs)
            if error:
                return error
            if not self._bag_pack_lines(bag):
                error = self._pack_bag_error(bag)
                if error:
                    return error
            code = (kwargs.get('code') or kwargs.get('skybill') or '').strip()
            if not code:
                return {'success': False, 'error': 'missing_code'}
            line = self._bag_line(bag, code)
            if not line:
                return dict(self._bag_result(bag), success=False,
                            error='parcel_not_in_bag', code=code)
            order = line.order_id
            code = line.tracking_number or code
        elif kwargs.get('order_id'):
            order_id = _to_id(kwargs['order_id'])
            order = Order.browse(order_id).exists() if order_id else Order
        else:
            code = kwargs.get('code') or kwargs.get('skybill') or kwargs.get('order')
            if not (code or '').strip():
                return {'success': False, 'error': 'missing_code'}
            order = Order._express_find(code)
        if not order or order.is_batch:
            return {'success': False, 'error': 'order_not_found'}
        carton = (kwargs.get('carton_code') or kwargs.get('package_code') or '').strip()
        # Double scan du PDA (2 requetes simultanees) : la seconde attend la
        # fin de la premiere, puis est rejouee par Odoo et voit son suivi ->
        # meme suivi, jamais une 2e expedition Express ni une 2e etiquette.
        _lock(env, 'skybox.pack', order.id)
        try:
            with request.env.cr.savepoint():
                sent, boxes = order._express_pack(carton or False, code)
        except UserError as e:
            order.invalidate_recordset()
            return {'success': False, 'error': 'pack_refused',
                    'message': str(e), 'state': order.state,
                    'order_id': order.id, 'order': order.name}
        if boxes:
            box_infos = [box._express_box_info() for box in boxes]
            # Premier colis traite : champs a plat (compatibilite).
            express = {k: v for k, v in box_infos[0].items()
                       if k not in ('parcel', 'skybill')}
        else:
            # Ancien ordre envoye en un seul carton.
            box_infos = []
            label = order.express_label
            express = {
                'state': order.express_state or None,
                'tracking_number': order.express_tracking_number or None,
                'message': order.express_message or None,
                'label_filename': order.express_label_filename or None,
                'label_pdf_base64': (label.decode() if isinstance(label, bytes)
                                     else label) or None,
            }
        express.update(
            boxes=box_infos,
            remaining=[b.tracking_number for b in order._express_pending_boxes()],
            order_tracking_numbers=order.express_tracking_number or None,
        )
        result = dict(self._order_summary(order),
                      success=sent,
                      order_packed=order.state not in ('new', 'picking', 'picked'),
                      package_code=order.package_code or None,
                      express=express)
        if bag:
            result['bag'] = self._bag_result(bag)
        # Etat de l'imprimante du packer : l'app peut prevenir tout de suite
        # si l'agent d'impression est arrete (l'etiquette attend).
        printer = env['skybox.printer'].sudo()._for_user(user)
        if printer:
            result['printer'] = printer._status_dict()
        if not sent:
            failed = boxes.filtered(lambda b: not b.express_tracking_number)
            result.update(error='express_failed', message=" | ".join(
                "%s : %s" % (b.tracking_number, b.express_message or '')
                for b in failed) or order.express_message)
        return result

    def _bag_line(self, bag, code):
        """Colis du bag scanne : par tracking, Skybill du colis ou Skybill
        envoye a Express. Plusieurs colis avec le meme Skybill (Skybill de
        l'ordre) : le premier pas encore envoye."""
        code = code.lower()
        matches = self._bag_pack_lines(bag).filtered(lambda l: code in {
            (l.tracking_number or '').lower(), (l.skybill_number or '').lower(),
            (l.parcel_id.skybill_number or '').lower(),
            (l._express_pkg_sn() or '').lower()})
        return (matches.filtered(lambda l: not l.express_tracking_number)[:1]
                or matches[:1])

    # ------------------------------------------------------------------
    # Cartons d'expedition : code carton -> Pret a expedier
    # ------------------------------------------------------------------
    def _carton_lines(self, env, code):
        """Colis emballes designes par `code` : tracking / Skybill / suivi
        Express d'un colis, ou n° / reference / Skybill d'un ordre (tous ses
        colis emballes)."""
        code = (code or '').strip()
        Line = env['skybox.preparation.order.line']
        if not code:
            return Line
        base = [('order_id.is_batch', '=', False), ('order_id.is_group', '=', False),
                ('order_id.state', 'not in', ('cancelled', 'dispatched')),
                ('pick_state', '!=', 'MISSING')]
        lines = Line.search(base + [
            '|', '|', '|',
            ('tracking_number', '=ilike', code),
            ('skybill_number', '=ilike', code),
            ('parcel_id.skybill_number', '=ilike', code),
            ('express_tracking_number', '=ilike', code)], order='id desc', limit=1)
        if lines:
            return lines
        orders = env['skybox.preparation.order'].search([
            ('is_batch', '=', False), ('is_group', '=', False),
            ('state', 'not in', ('cancelled', 'dispatched')),
            '|', '|', ('name', '=ilike', code), ('reference', '=ilike', code),
            ('skybill_number', '=ilike', code)], order='id desc', limit=1)
        return orders._express_boxes() if orders else Line

    def _bag_session_remaining(self, session):
        """Colis du bag pas encore mis dans un carton."""
        return self._bag_pack_lines(session.bag_id).filtered(lambda l: not l.carton_id)

    def _bag_session_dict(self, session, with_parcels=False):
        if not session:
            return None
        is_open = session.state == 'open'
        remaining = self._bag_session_remaining(session) if is_open else \
            session.env['skybox.preparation.order.line']
        scanned = session.line_ids
        data = {
            'bag': session.bag_id.name,
            'bag_id': session.bag_id.id,
            'state': session.state,
            'scanned': len(scanned),
            'remaining': len(remaining) if is_open else session.remaining_at_close,
            'expected': len(scanned) + (len(remaining) if is_open
                                        else session.remaining_at_close),
            'forced': session.forced,
            'opened_at': fields.Datetime.to_string(session.open_date) or None,
            'closed_at': fields.Datetime.to_string(session.close_date) or None,
            'agent': session.user_id.name or None,
        }
        if with_parcels:
            data['parcels'] = [{
                'parcel': l.tracking_number or None,
                'skybill': l._express_pkg_sn() or l.skybill_number or None,
                'order': l.order_id.name,
                'client': l.order_id.partner_id.name or l.order_id.ship_to_name or None,
                'weight': l.weight,
                'scanned': l in scanned,
                'express_tracking_number': l.express_tracking_display or None,
            } for l in (scanned | remaining).sorted('id')]
        return data

    def _carton_dict(self, carton):
        lines = carton.line_ids.sorted('id')
        current = carton._current_bag_session()
        return {
            'carton_id': carton.id,
            'carton': carton.name,
            'closed': carton.closed,
            'state': 'closed' if carton.closed else 'open',
            'weight_kg': carton.weight_kg or None,
            'count': len(lines),
            'bags': [self._bag_session_dict(s) for s in carton.bag_session_ids],
            'current_bag': self._bag_session_dict(current, with_parcels=True),
            'parcels': [{
                'parcel': l.tracking_number or None,
                'bag': l.carton_bag_id.bag_id.name or None,
                'skybill': l._shiplik_skybill() or None,
                'piece': l.express_piece_label or None,
                'order': l.order_id.name,
                'order_state': l.order_id.state,
                'express_tracking_number': l.express_tracking_display or None,
                'status': 'ready',
                'backoffice_state': l.shiplik_state or None,
            } for l in lines],
            'backoffice': {
                'state': carton.shiplik_state or None,
                'status': carton.shiplik_status or None,
                'bag_number': carton.shiplik_bag_number or None,
                'code': carton.shiplik_code or None,
                'message': carton.shiplik_message or None,
            },
        }

    def _carton_code(self, kwargs):
        return (kwargs.get('carton') or kwargs.get('carton_code')
                or kwargs.get('package_code') or kwargs.get('bag') or '').strip()

    def _carton_run(self, kwargs, action, create=False):
        """Execute `action(env, carton)` dans un savepoint ; erreurs metier
        -> carton_refused avec le contenu du carton."""
        user, error = self._agent(kwargs)
        if error:
            return error
        env = self._agent_env(user)
        code = self._carton_code(kwargs)
        if not code:
            return {'success': False, 'error': 'missing_carton_code'}
        # Double scan : le meme carton n'est jamais cree deux fois.
        _lock(env, 'skybox.carton', code.lower())
        Carton = env['skybox.expedition.carton']
        carton = Carton.search([('name', '=ilike', code)], limit=1)
        if not carton and not create:
            return {'success': False, 'error': 'carton_not_found', 'carton': code}
        try:
            with request.env.cr.savepoint():
                carton = carton or Carton._get_or_create(code)
                extra = action(env, carton)
        except _StepAborted as e:
            carton = Carton.search([('name', '=ilike', code)], limit=1)
            return dict(self._carton_dict(carton) if carton else {'carton': code}, **e.error)
        except UserError as e:
            carton = Carton.search([('name', '=ilike', code)], limit=1)
            return dict(self._carton_dict(carton) if carton else {'carton': code},
                        success=False, error='carton_refused', message=str(e))
        carton.invalidate_recordset()
        return dict(self._carton_dict(carton), success=True,
                    **(extra if isinstance(extra, dict) else {}))

    def _carton_add_action(self, kwargs):
        def action(env, carton):
            lines = self._carton_lines(env, kwargs.get('code'))
            if not lines:
                raise _StepAborted({'success': False, 'error': 'parcel_not_found',
                                    'message': "Colis emballe introuvable : %s"
                                               % (kwargs.get('code') or '')})
            carton._add_lines(lines)
        return action

    @http.route('/skybox/api/order/carton', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_order_carton(self, **kwargs):
        """Affecte un code carton a un colis emballe -> Pret a expedier.
        L'ordre passe en Pret a expedier quand tous ses colis ont un carton.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON : {"code": "<Skybill / tracking / suivi Express du colis,
                       ou n° / reference de l'ordre (tous ses colis)>",
                      "carton_code": "CTN-0001"}
        Le carton est cree au premier scan. "carton_code": "" retire le(s)
        colis de leur carton (s'il n'est pas ferme)."""
        if 'carton_code' not in kwargs and 'carton' not in kwargs:
            user, error = self._agent(kwargs)
            return error or {'success': False, 'error': 'missing_carton_code'}
        if not self._carton_code(kwargs):
            # Retrait du carton.
            user, error = self._agent(kwargs)
            if error:
                return error
            env = self._agent_env(user)
            lines = self._carton_lines(env, kwargs.get('code'))
            if not lines:
                return {'success': False, 'error': 'parcel_not_found'}
            cartons = lines.mapped('carton_id')
            if any(cartons.mapped('closed')):
                return {'success': False, 'error': 'carton_refused',
                        'message': "Carton ferme : rouvrez-le d'abord."}
            lines.write({'carton_id': False})
            return {'success': True, 'removed': lines.mapped('tracking_number'),
                    'cartons': [self._carton_dict(c) for c in cartons]}
        return self._carton_run(kwargs, self._carton_add_action(kwargs), create=True)

    @http.route('/skybox/api/carton', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_carton(self, **kwargs):
        """Contenu d'un carton. Corps : {"carton": "CTN-0001"}."""
        return self._carton_run(kwargs, lambda env, carton: None)

    @http.route('/skybox/api/carton/add', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_carton_add(self, **kwargs):
        """Met un colis emballe dans le carton (cree au premier scan) ->
        Pret a expedier. Corps : {"carton": "CTN-0001", "code": "<Skybill...>"}."""
        return self._carton_run(kwargs, self._carton_add_action(kwargs), create=True)

    @http.route('/skybox/api/carton/remove', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_carton_remove(self, **kwargs):
        """Retire un colis du carton. Corps : {"carton": "...", "code": "..."}."""
        def action(env, carton):
            lines = self._carton_lines(env, kwargs.get('code'))
            if not lines:
                raise _StepAborted({'success': False, 'error': 'parcel_not_found',
                                    'message': "Colis introuvable : %s" % (kwargs.get('code') or '')})
            carton._remove_lines(lines)
        return self._carton_run(kwargs, action)

    @http.route('/skybox/api/carton/close', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_carton_close(self, **kwargs):
        """Ferme le carton et le pousse au backoffice.
        Corps : {"carton": "CTN-00042"} ; "weight_kg" optionnel : sans lui,
        le poids est calcule (somme des poids des colis).
        Un bag encore ouvert dans le carton est ferme automatiquement."""
        def action(env, carton):
            if carton.closed:
                raise _StepAborted({'success': False, 'error': 'carton_closed'})
            current = carton._current_bag_session()
            if current:
                self._close_bag_session(current, force=True)
            weight = kwargs.get('weight_kg', kwargs.get('weightKg'))
            try:
                weight = float(weight or 0)
            except (TypeError, ValueError):
                weight = 0.0
            auto = weight <= 0
            if auto:
                weight = carton._auto_weight()
            if weight <= 0:
                raise _StepAborted({
                    'success': False, 'error': 'weight_required',
                    'message': "Poids des colis inconnu : envoyez weight_kg."})
            carton._close(weight)
            # Etiquette du carton sur l'imprimante de l'agent.
            printed = bool(carton._print_carton_label(env.user))
            return {'weight_auto': auto, 'label_printed': printed}
        return self._carton_run(kwargs, action)

    # ------------------------------------------------------------------
    # Emballage carton -> bags -> colis
    # ------------------------------------------------------------------
    @http.route('/skybox/api/carton/new', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_carton_new(self, **kwargs):
        """Nouveau carton, code genere par Odoo (CTN-00042). Corps : {}."""
        user, error = self._agent(kwargs)
        if error:
            return error
        env = self._agent_env(user)
        Carton = env['skybox.expedition.carton']
        carton = Carton.create({'name': Carton._new_code()})
        return dict(self._carton_dict(carton), success=True)

    @http.route('/skybox/api/carton/bag/open', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_carton_bag_open(self, **kwargs):
        """Ouvre un bag dans le carton (un seul a la fois) -> colis a scanner.
        Corps : {"carton": "CTN-00042", "bag": "PICKING-01"}.
        Meme bag deja ouvert : reprise. Erreurs : carton_closed,
        bag_already_open (+ current_bag), bag_not_found, bag_empty."""
        bag_kwargs = {'bag': kwargs.get('bag'), 'bag_id': kwargs.get('bag_id')}
        if not (bag_kwargs['bag'] or bag_kwargs['bag_id']):
            user, error = self._agent(kwargs)
            return error or {'success': False, 'error': 'missing_bag'}

        def action(env, carton):
            if carton.closed:
                raise _StepAborted({'success': False, 'error': 'carton_closed'})
            bag, error = self._find_bag(env, bag_kwargs)
            if error:
                raise _StepAborted(error)
            current = carton._current_bag_session()
            if current and current.bag_id != bag:
                raise _StepAborted({
                    'success': False, 'error': 'bag_already_open',
                    'message': "Le bag %s est encore ouvert dans ce carton : "
                               "fermez-le d'abord." % current.bag_id.name})
            if current:
                return {'resumed': True}
            if not self._bag_pack_lines(bag).filtered(lambda l: not l.carton_id):
                raise _StepAborted({
                    'success': False, 'error': 'bag_empty', 'bag': bag.name,
                    'message': "Le bag %s ne contient aucun colis a emballer." % bag.name})
            env['skybox.carton.bag'].create({'carton_id': carton.id, 'bag_id': bag.id})
            return {'resumed': False}
        return self._carton_run(kwargs, action)

    @http.route('/skybox/api/carton/scan', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_carton_scan(self, **kwargs):
        """Scan d'un colis du bag ouvert : expedition Express + etiquette
        imprimee sur l'imprimante de l'agent + colis ajoute au carton.
        Corps : {"carton": "CTN-00042", "code": "<Skybill ou tracking>"}.
        Deja dans ce carton : etiquette reimprimee, pas ajoute deux fois."""
        def action(env, carton):
            if carton.closed:
                raise _StepAborted({'success': False, 'error': 'carton_closed'})
            session = carton._current_bag_session()
            if not session:
                raise _StepAborted({'success': False, 'error': 'no_bag_open',
                                    'message': "Scannez d'abord un bag."})
            code = (kwargs.get('code') or kwargs.get('skybill') or '').strip()
            if not code:
                raise _StepAborted({'success': False, 'error': 'missing_code'})
            line = self._bag_line(session.bag_id, code)
            if not line:
                raise _StepAborted({'success': False, 'error': 'parcel_not_in_bag',
                                    'code': code, 'bag': session.bag_id.name})
            if line.carton_id and line.carton_id != carton:
                raise _StepAborted({
                    'success': False, 'error': 'parcel_in_other_carton',
                    'carton_of_parcel': line.carton_id.name,
                    'message': "Le colis %s est deja dans le carton %s."
                               % (line.tracking_number, line.carton_id.name)})
            order = line.order_id
            if order.state in ('new', 'picking'):
                raise _StepAborted({
                    'success': False, 'error': 'order_not_picked',
                    'order': order.name,
                    'message': "L'ordre %s n'est pas encore picke." % order.name})
            already = line.carton_id == carton
            # Double scan : jamais deux expeditions Express pour le meme ordre.
            _lock(env, 'skybox.pack', order.id)
            order._express_pack(carton.name, line.tracking_number)
            if not line.express_tracking_number and not line.express_tracking_display:
                raise _StepAborted({
                    'success': False, 'error': 'express_failed',
                    'parcel': line.tracking_number,
                    'message': line.express_message or order.express_message
                    or "Expedition Express refusee."})
            if not already:
                carton._add_lines(line)
                line.carton_bag_id = session
            extra = {
                'scanned': {
                    'parcel': line.tracking_number,
                    'order': order.name,
                    'express_tracking_number': line.express_tracking_display or None,
                    'already_in_carton': already,
                    'label_printed': True,
                },
                'order_remaining': [b.tracking_number for b in order._express_pending_boxes()],
                'order_packed': order.state not in ('new', 'picking', 'picked'),
            }
            printer = env['skybox.printer'].sudo()._for_user(env.user)
            if printer:
                extra['printer'] = printer._status_dict()
            return extra
        return self._carton_run(kwargs, action)

    @http.route('/skybox/api/carton/bag/close', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_carton_bag_close(self, **kwargs):
        """Ferme le bag ouvert du carton. Corps : {"carton": "CTN-00042"} ;
        colis non scannes -> bag_not_complete, sauf avec "force": true (ils
        restent dans le bag)."""
        def action(env, carton):
            session = carton._current_bag_session()
            if not session:
                raise _StepAborted({'success': False, 'error': 'no_bag_open'})
            remaining = self._bag_session_remaining(session)
            if remaining and not kwargs.get('force'):
                raise _StepAborted({
                    'success': False, 'error': 'bag_not_complete',
                    'remaining': remaining.mapped('tracking_number'),
                    'message': "%s colis pas encore scanne(s) dans le bag %s : "
                               "envoyez force=true pour fermer quand meme."
                               % (len(remaining), session.bag_id.name)})
            self._close_bag_session(session, force=True)
            return {'closed_bag': self._bag_session_dict(session)}
        return self._carton_run(kwargs, action)

    def _close_bag_session(self, session, force=False):
        remaining = self._bag_session_remaining(session)
        session.write({
            'state': 'closed',
            'close_date': fields.Datetime.now(),
            'remaining_at_close': len(remaining),
            'forced': bool(remaining),
        })

    @http.route('/skybox/api/carton/reopen', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_carton_reopen(self, **kwargs):
        """Rouvre un carton ferme. Corps : {"carton": "CTN-0001"}."""
        return self._carton_run(kwargs, lambda env, carton: carton._reopen())

    def _scan_line(self, order, item):
        """Etat de prelevement d'un colis de l'ordre (passe un ordre Nouveau
        en Picking). Retourne (ligne, None) ou (None, erreur)."""
        tracking = (item.get('tracking_number') or '').strip()
        if not tracking:
            return None, {'success': False, 'error': 'missing_tracking_number'}
        pick_state = (item.get('pick_state') or 'PICKED').upper()
        if pick_state not in PICK_STATES:
            return None, {'success': False, 'error': 'invalid_pick_state',
                          'tracking_number': tracking}
        if order.state not in ('new', 'picking'):
            return None, {'success': False, 'error': 'order_not_in_picking',
                          'state': order.state}
        if order._cancel_blocked():
            return None, {'success': False, 'error': 'cancel_requested',
                          'message': "Shiplik demande l'annulation de cet "
                                     "ordre : attendez la decision du "
                                     "responsable."}
        line = order.line_ids.filtered(
            lambda l: (l.tracking_number or '').lower() == tracking.lower())[:1]
        if not line:
            return None, {'success': False, 'error': 'parcel_not_in_order',
                          'tracking_number': tracking}
        try:
            if order.state == 'new':
                order.action_picking()
            line.pick_state = pick_state
        except UserError as e:
            return None, {'success': False, 'error': 'step_refused',
                          'message': str(e)}
        return line, None

    def _step_order(self, order, item):
        """Colis (optionnel) puis etape d'un ordre, en une seule fois : en cas
        d'erreur, l'ordre est remis dans son etat initial."""
        step = (item.get('step') or '').strip().lower()
        if step not in STEP_ACTIONS:
            return {'success': False, 'error': 'invalid_step',
                    'allowed': list(STEP_ACTIONS)}
        if step == 'packed':
            # Meme protection que /pack : un double envoi ne cree jamais deux
            # expeditions Express.
            _lock(order.env, 'skybox.pack', order.id)
        parcels = item.get('parcels') or []
        if not isinstance(parcels, list):
            return {'success': False, 'error': 'invalid_parcels'}
        try:
            with request.env.cr.savepoint():
                for parcel in parcels:
                    _line, error = self._scan_line(
                        order, parcel if isinstance(parcel, dict) else {})
                    if error:
                        raise _StepAborted(error)
                if not self._step_allowed(order, step):
                    raise _StepAborted({'success': False,
                                        'error': 'step_not_allowed',
                                        'state': order.state})
                if step == 'packed' and item.get('package_code'):
                    order.package_code = item['package_code']
                getattr(order, STEP_ACTIONS[step])()
        except _StepAborted as e:
            order.invalidate_recordset()
            order.line_ids.invalidate_recordset()
            return e.error
        except UserError as e:
            order.invalidate_recordset()
            order.line_ids.invalidate_recordset()
            return {'success': False, 'error': 'step_refused',
                    'message': str(e)}
        if step == 'packed' and order.state in ('new', 'picking', 'picked'):
            # Express a refuse au moins un colis : l'ordre n'est pas Packed.
            # Pas de retour en arriere : les colis acceptes gardent leur
            # expedition (un renvoi creerait un doublon chez Express).
            return {'success': False, 'error': 'express_failed',
                    'message': order.express_message, 'state': order.state}
        return dict(self._order_detail(order), success=True,
                    sync_message=order.sync_message or None)


    # ------------------------------------------------------------------
    # Remise au transporteur (handover) : scan des cartons -> Expedie
    # ------------------------------------------------------------------
    def _handover_carton_dict(self, carton):
        orders = carton._handover_orders()
        return {
            'carton_id': carton.id,
            'carton': carton.name,
            'closed': carton.closed,
            'shipped': carton.shipped,
            'count': len(carton.line_ids),
            'weight_kg': carton.weight_kg or None,
            'courier': carton.courier_id.name or None,
            'shipped_at': _dt(carton.shipped_at),
            'orders': [{'order_id': o.id, 'order': o.name, 'state': o.state,
                        'client': o.partner_id.name or o.ship_to_name or None}
                       for o in orders],
            'parcels': [{'parcel': l.tracking_number or None,
                         'order': l.order_id.name,
                         'express_tracking_number': l.express_tracking_display or None}
                        for l in carton.line_ids.sorted('id')],
        }

    def _handover_check(self, env, code):
        """(carton, erreur) pour un code carton scanne."""
        code = (code or '').strip()
        if not code:
            return None, {'success': False, 'error': 'missing_carton_code'}
        carton = env['skybox.expedition.carton'].search([('name', '=ilike', code)], limit=1)
        if not carton:
            return None, {'success': False, 'error': 'carton_not_found', 'carton': code,
                          'message': "Carton %s introuvable." % code}
        error = carton._handover_error()
        if error:
            return carton, dict(self._handover_carton_dict(carton), success=False,
                                error=error[0], message=error[1])
        return carton, None

    @http.route('/skybox/api/handover/couriers', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_handover_couriers(self, **kwargs):
        """Transporteurs actifs (menu Transporteurs) pour la remise. Corps : {}."""
        user, error = self._agent(kwargs)
        if error:
            return error
        couriers = self._agent_env(user)['skybox.courier'].search([])
        return {'success': True, 'count': len(couriers),
                'couriers': [{'courier_id': c.id, 'name': c.name, 'code': c.code or None}
                             for c in couriers]}

    @http.route('/skybox/api/handover/check', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_handover_check(self, **kwargs):
        """Scan d'un carton a remettre : verifie qu'il existe, est ferme et pas
        encore remis (rien n'est modifie). Corps : {"carton": "CTN-00042"}."""
        user, error = self._agent(kwargs)
        if error:
            return error
        carton, error = self._handover_check(self._agent_env(user), self._carton_code(kwargs))
        if error:
            return error
        return dict(self._handover_carton_dict(carton), success=True)

    @http.route('/skybox/api/handover', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_handover(self, **kwargs):
        """Remise des cartons scannes au transporteur (tout ou rien).
        Corps : {"courier_id": 3, "cartons": ["CTN-00042", "CTN-00043"]}
        (ou "courier": code / nom du transporteur).
        Cartons -> Expedies ; chaque ordre dont tous les colis sont dans des
        cartons remis passe en Expedie (DISPATCHED envoye a Shiplik)."""
        user, error = self._agent(kwargs)
        if error:
            return error
        env = self._agent_env(user)
        Courier = env['skybox.courier']
        courier = Courier
        if kwargs.get('courier_id'):
            courier = Courier.browse(_to_id(kwargs['courier_id']) or 0).exists()
        elif str(kwargs.get('courier') or '').strip():
            name = str(kwargs['courier']).strip()
            courier = Courier.search([('code', '=ilike', name)], limit=1) \
                or Courier.search([('name', '=ilike', name)], limit=1)
        elif not kwargs.get('courier'):
            return {'success': False, 'error': 'missing_courier'}
        if not courier or not courier.active:
            return {'success': False, 'error': 'courier_not_found'}
        codes = kwargs.get('cartons') or []
        if isinstance(codes, str):
            codes = [codes]
        codes = list(dict.fromkeys(
            ((c.get('carton') if isinstance(c, dict) else c) or '').strip()
            for c in codes if c))
        codes = [c for c in codes if c]
        if not codes:
            return {'success': False, 'error': 'missing_cartons'}
        for code in sorted(c.lower() for c in codes):
            _lock(env, 'skybox.carton', code)
        cartons = env['skybox.expedition.carton']
        refused = []
        for code in codes:
            carton, error = self._handover_check(env, code)
            if error:
                refused.append(dict(error, carton=code))
            else:
                cartons |= carton
        if refused:
            # Tout ou rien : un carton refuse -> aucun carton n'est remis.
            return {'success': False, 'error': 'cartons_refused',
                    'message': " | ".join(r.get('message') or r['error'] for r in refused),
                    'refused': refused}
        try:
            with request.env.cr.savepoint():
                shipped, waiting = cartons._handover(courier, user)
        except UserError as e:
            return {'success': False, 'error': 'handover_refused', 'message': str(e)}
        return {
            'success': True,
            'courier': {'courier_id': courier.id, 'name': courier.name,
                        'code': courier.code or None},
            'agent': user.name,
            'date': _dt(fields.Datetime.now()),
            'delivery': cartons[:1].delivery_id.name or None,
            'count': len(cartons),
            'parcels': len(cartons.line_ids),
            'cartons': [self._handover_carton_dict(c) for c in cartons],
            'orders_shipped': [{'order_id': o.id, 'order': o.name} for o in shipped],
            'orders_waiting': [{
                'order_id': o.id, 'order': o.name,
                'missing_cartons': sorted(set(
                    cartons._handover_parcels(o).filtered(
                        lambda l: not l.carton_id.shipped).mapped(
                        lambda l: l.carton_id.name or 'sans carton'))),
            } for o in waiting],
        }

class _StepAborted(Exception):
    """Annule les modifications d'un ordre (savepoint) avec cette erreur."""

    def __init__(self, error):
        super().__init__(error.get('error'))
        self.error = error
