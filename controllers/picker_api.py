# -*- coding: utf-8 -*-
from odoo import fields, http
from odoo.exceptions import UserError
from odoo.http import request

from .main import SkyboxLoginController, _to_id

# Etapes que le picker peut faire depuis l'app (Expedie reste dans Odoo).
STEP_ACTIONS = {
    'picking': 'action_picking',
    'picked': 'action_picked',
    'packed': 'action_packed',
    'ready': 'action_ready',
}
PICK_STATES = ('PICKED', 'MISSING', 'DAMAGED')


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
                and self._user_role(user) not in ('admin', 'manager')):
            return None, {'success': False, 'error': 'not_your_order'}
        return order, None

    def _order_summary(self, order):
        lines = order.line_ids
        return {
            'order_id': order.id,
            'order': order.name,
            'reference': order.reference,
            'state': order.state,
            'state_label': dict(order._fields['state'].selection)[order.state],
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
                'bag': line.bag_id.name or line.current_bag_code or None,
                'zone': line.zone_code or None,
                'aisle': line.aisle_code or None,
                'rack': line.rack_code or None,
                'location': line.location_id.complete_name or line.location_code or None,
                'wh_location': line.wh_location_id.complete_name or None,
                'wh_location_id': line.wh_location_id.id or None,
                'wh_bag': line.wh_bag_id.name or None,
                'weight': line.weight,
                'fragile': line.fragile,
                'pick_state': line.pick_state or None,
                'parcel_state': line.parcel_state,
            } for line in order.line_ids],
        })
        return data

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
                     "pick_state": "PICKED" | "MISSING" | "DAMAGED"}
        Un ordre "Nouveau" passe automatiquement en "Picking".
        """
        user, error = self._agent(kwargs, 'picker')
        if error:
            return error
        order, error = self._order_for(user, kwargs)
        if error:
            return error
        line, error = self._scan_line(order, kwargs)
        if error:
            return error
        # Tous les colis scannes -> l'ordre passe en Picked automatiquement.
        order._autoadvance_picked()
        return dict(self._order_summary(order), success=True,
                    line_id=line.id, tracking_number=line.tracking_number,
                    pick_state=line.pick_state,
                    parcel_state=line.parcel_state)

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
        for line in bag.skybox_picking_line_ids.sorted(lambda l: (l.order_id.id, l.id)):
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

    def _pack_bag_error(self, bag):
        """Le packer ne peut scanner qu'un bag de picking qui contient des
        colis a emballer. Bag de reception (ouvert, ou colis en attente de
        traitement / rangement) -> not_a_picking_bag ; rien a emballer ->
        bag_empty."""
        if bag.skybox_picking_line_ids:
            return None
        base = {'success': False, 'bag': bag.name, 'bag_id': bag.id}
        bag_type = bag.skybox_bag_type_id
        type_code = (bag_type.code or bag_type.name or '').upper()
        if bag_type and not type_code.startswith('PICK'):
            # Bag d'un autre type (Reception, Processing, Packaging...).
            return dict(base, error='not_a_picking_bag',
                        bag_type=bag_type.name,
                        message="Le bag %s est un bag %s, pas un bag de picking : "
                                "scannez le bag de picking (ex. PICKING-01)."
                                % (bag.name, bag_type.name))
        if bag.skybox_open_state != 'closed' or bag.skybox_order_ids:
            return dict(base, error='not_a_picking_bag',
                        message="Le bag %s est un bag de reception (%s) : il "
                                "ne contient aucun colis a emballer." % (
                                    bag.name,
                                    "ouvert" if bag.skybox_open_state != 'closed'
                                    else "%s colis en reception" % len(bag.skybox_order_ids)))
        return dict(base, error='bag_empty',
                    message="Le bag %s ne contient aucun colis a emballer." % bag.name)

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
            if not bag.skybox_picking_line_ids:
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
        matches = bag.skybox_picking_line_ids.filtered(lambda l: code in {
            (l.tracking_number or '').lower(), (l.skybill_number or '').lower(),
            (l.parcel_id.skybill_number or '').lower(),
            (l._express_pkg_sn() or '').lower()})
        return (matches.filtered(lambda l: not l.express_tracking_number)[:1]
                or matches[:1])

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
                          'message': "Skybox demande l'annulation de cet "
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


class _StepAborted(Exception):
    """Annule les modifications d'un ordre (savepoint) avec cette erreur."""

    def __init__(self, error):
        super().__init__(error.get('error'))
        self.error = error
