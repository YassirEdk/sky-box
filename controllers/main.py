# -*- coding: utf-8 -*-
import logging

from odoo import fields, http
from odoo.exceptions import AccessDenied
from odoo.http import request

_logger = logging.getLogger(__name__)

# Roles Skybox : cases a cocher independantes sur l'utilisateur (un
# utilisateur peut en avoir plusieurs). Admin implique tous les autres.
# Ordre : du plus haut au plus bas (le premier = "role" principal renvoye a
# l'app pour compatibilite).
ROLES = ('admin', 'manager', 'agent', 'picker', 'packer')
# Roles qui ont acces a toutes les routes de l'app.
ALL_ACCESS_ROLES = ('admin', 'manager')


def _to_id(value):
    """Identifiant envoye par l'app -> int, ou None s'il est invalide."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _lock(env, *parts):
    """Serialise deux requetes simultanees sur la meme ressource (meme colis,
    meme agent) : la seconde est rejouee par Odoo apres le commit de la
    premiere et voit son resultat (voir skybox.api.lock)."""
    env['skybox.api.lock'].sudo()._acquire(*parts)


class SkyboxLoginController(http.Controller):

    def _user_roles(self, user):
        """Roles Skybox coches sur l'utilisateur, du plus haut au plus bas
        (ex: ['agent', 'packer'])."""
        groups = user.sudo().groups_id
        roles = []
        for role in ROLES:
            grp = request.env.ref('skybox_custom.group_skybox_%s' % role,
                                  raise_if_not_found=False)
            if grp and grp in groups:
                roles.append(role)
        return roles

    def _user_role(self, user):
        """Role principal (le plus haut coche) : garde pour compatibilite
        avec l'app, qui lisait un seul role."""
        roles = self._user_roles(user)
        return roles[0] if roles else None

    @staticmethod
    def _role_allowed(roles, required):
        """La route qui exige `required` est-elle permise avec ces roles ?
        'any' : n'importe quel role Skybox. Admin / Manager : tout."""
        if not roles:
            return False
        if required == 'any' or any(r in roles for r in ALL_ACCESS_ROLES):
            return True
        return required in roles

    def _bearer_token(self, kwargs):
        """Recupere le jeton depuis l'en-tete Authorization ou le corps."""
        auth = request.httprequest.headers.get('Authorization') or ''
        if auth.startswith('Bearer '):
            return auth[7:].strip()
        return kwargs.get('access_token')

    @http.route('/skybox/api/login', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_login(self, **kwargs):
        """Odoo comme authentificateur.

        Un programme externe envoie sa cle API (type Login) + les identifiants
        d'un utilisateur Odoo. Odoo verifie et renvoie le resultat.

        Corps JSON attendu:
            {"api_key": "...", "email": "...", "password": "..."}
        (l'email peut aussi etre passe sous la cle "login")
        La cle API peut aussi etre fournie dans l'en-tete X-API-KEY.
        """
        api_key = (kwargs.get('api_key')
                   or request.httprequest.headers.get('X-API-KEY'))
        login = kwargs.get('email') or kwargs.get('login')
        password = kwargs.get('password')

        # 1) Autoriser le programme appelant via une cle de type "login".
        key_rec = request.env['skybox.api.key'].sudo().search([
            ('api_type', '=', 'login'),
            ('active', '=', True),
            ('key', '=', api_key),
        ], limit=1)
        if not key_rec:
            return {'success': False, 'error': 'invalid_api_key'}

        key_rec._touch()

        if not login or not password:
            return {'success': False, 'error': 'missing_credentials'}

        # 1bis) Anti-brute-force : blocage temporaire apres trop d'echecs.
        ip = request.httprequest.remote_addr or '0.0.0.0'
        attempt = request.env['skybox.login.attempt']
        retry_after = attempt._locked_seconds(ip, login)
        if retry_after:
            return {'success': False, 'error': 'too_many_attempts',
                    'retry_after': retry_after}

        # 2) Verifier les identifiants de l'utilisateur Odoo.
        db = request.env.cr.dbname
        Users = request.env['res.users']
        try:
            try:
                # Odoo 17.3+/18 : credential est un dict, retour = auth_info.
                result = Users.authenticate(
                    db,
                    {'type': 'password', 'login': login, 'password': password},
                    {'interactive': False},
                )
            except TypeError:
                # Ancienne signature (Odoo <= 17.2) : (db, login, password, env).
                result = Users.authenticate(
                    db, login, password, {'interactive': False})
            uid = result.get('uid') if isinstance(result, dict) else result
        except AccessDenied:
            uid = False
        except Exception:  # noqa: BLE001
            # Erreur technique (base, module...) : ce n'est pas un mauvais mot
            # de passe, on ne compte pas d'echec (sinon blocage a tort).
            _logger.exception("Skybox login : erreur d'authentification pour %s", login)
            return {'success': False, 'error': 'invalid_credentials'}

        if not uid:
            attempt._register_failure(ip, login)
            return {'success': False, 'error': 'invalid_credentials'}

        attempt._register_success(ip, login)
        user = request.env['res.users'].sudo().browse(uid)
        token = request.env['skybox.access.token']._issue(user, key_rec)
        request.env['skybox.login.log']._log(
            user, 'login', 'mobile', note="Connexion depuis l'app")
        roles = self._user_roles(user)
        Order = request.env['skybox.preparation.order'].sudo()
        if Order._cycle_member(user):
            # Picker ou Admin : entre dans le cycle d'affectation des batches.
            Order._picker_login(user)
        return {
            'success': True,
            'access_token': token.token,
            'expiry': fields.Datetime.to_string(token.expiry),
            'uid': user.id,
            'name': user.name,
            'login': user.login,
            'email': user.email or None,
            'role': roles[0] if roles else None,
            'roles': roles,
        }

    @http.route('/skybox/api/me', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_me(self, **kwargs):
        """Renvoie l'utilisateur correspondant au jeton d'acces.

        En-tete: Authorization: Bearer <access_token>
        (ou corps JSON: {"access_token": "..."})
        """
        token = request.env['skybox.access.token']._validate(
            self._bearer_token(kwargs))
        if not token:
            return {'success': False, 'error': 'invalid_token'}
        user = token.user_id
        return {
            'success': True,
            'uid': user.id,
            'name': user.name,
            'login': user.login,
            'email': user.email or None,
            'role': self._user_role(user),
            'roles': self._user_roles(user),
            'expiry': fields.Datetime.to_string(token.expiry),
        }

    @http.route('/skybox/api/logout', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_logout(self, **kwargs):
        """Revoque le jeton d'acces (deconnexion)."""
        raw = self._bearer_token(kwargs)
        rec = request.env['skybox.access.token'].sudo().search(
            [('token', '=', raw)], limit=1)
        if rec and rec.active:
            rec.write({'active': False, 'last_used': fields.Datetime.now()})
            request.env['skybox.login.log']._log(
                rec.user_id, 'logout', 'mobile', note="Deconnexion depuis l'app")
            Order = request.env['skybox.preparation.order'].sudo()
            if Order._cycle_member(rec.user_id):
                Order._picker_logout(rec.user_id)
        return {'success': True}

    def _agent(self, kwargs, min_role='packer'):
        """Retourne (utilisateur du jeton, None) ou (None, erreur).
        `min_role` : role exige par la route ('agent', 'picker', 'packer' ou
        'any'), voir _role_allowed."""
        token = request.env['skybox.access.token']._validate(
            self._bearer_token(kwargs))
        if not token:
            return None, {'success': False, 'error': 'invalid_token'}
        user = token.user_id
        if not self._role_allowed(self._user_roles(user), min_role):
            return None, {'success': False, 'error': 'access_denied'}
        return user, None

    def _agent_env(self, user):
        """Environnement "agent" : sudo pour les droits, mais env.user = agent
        (createur des enregistrements + agent dans l'historique).
        Langue fixee en francais : les messages renvoyes a l'app mobile
        (erreurs, libelles de statut) restent en francais quelle que soit la
        langue d'Odoo."""
        return request.env(user=user.id, su=True,
                           context=dict(request.env.context, lang='fr_FR'))

    def _find_bag(self, env, kwargs):
        """Bag (obligatoire) par id ("bag_id") ou par nom ("bag").
        Retourne (bag, None) ou (None, erreur)."""
        Package = env['stock.quant.package']
        bag_id = kwargs.get('bag_id')
        bag_name = (kwargs.get('bag') or '').strip()
        if not bag_id and not bag_name:
            return None, {'success': False, 'error': 'missing_bag'}
        if bag_id:
            bag_id = _to_id(bag_id)
            bag = Package.browse(bag_id).exists() if bag_id else Package
        else:
            bag = Package.search([('name', '=ilike', bag_name)], limit=1)
        if not bag:
            return None, {'success': False, 'error': 'bag_not_found'}
        return bag, None

    def _find_location(self, env, kwargs):
        """Emplacement interne (obligatoire) par id ("location_id") ou par
        code-barres / nom complet / nom ("location").
        Retourne (emplacement, None) ou (None, erreur)."""
        Location = env['stock.location']
        loc_id = kwargs.get('location_id')
        loc_name = (kwargs.get('location') or '').strip()
        if not loc_id and not loc_name:
            return None, {'success': False, 'error': 'missing_location'}
        internal = [('usage', '=', 'internal')]
        if loc_id:
            loc_id = _to_id(loc_id)
            location = Location.search(
                internal + [('id', '=', loc_id)], limit=1) if loc_id else Location
        else:
            location = Location.browse()
            for field in ('barcode', 'complete_name', 'name'):
                location = Location.search(
                    internal + [(field, '=ilike', loc_name)], limit=1)
                if location:
                    break
        if not location:
            return None, {'success': False, 'error': 'location_not_found'}
        return location, None

    def _receipt_picking_type(self, user):
        """Type d'operation Reception de l'entrepot de l'agent."""
        env = request.env
        warehouse = user.warehouse_id
        if not warehouse:
            employee = env['hr.employee'].sudo().search(
                [('user_id', '=', user.id)], limit=1)
            warehouse = employee.warehouse_id
        if warehouse and warehouse.in_type_id:
            return warehouse.in_type_id
        return env['stock.picking.type'].sudo().search([
            ('code', '=', 'incoming'),
            ('company_id', 'in', user.company_ids.ids),
        ], limit=1)

    @http.route('/skybox/api/receive', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_receive(self, **kwargs):
        """Cree une reception depuis l'app mobile.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON attendu:
            {"tracking_number": "...", "bag": "BAG001",
             "courier": "DHL" (optionnel), "notes": "..." (optionnel)}
        "bag" accepte le nom du bag ou son id ("bag_id").
        L'agent est l'utilisateur du jeton ; la reception et le bag sont
        enregistres dans l'historique.
        """
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error

        tracking_number = (kwargs.get('tracking_number') or '').strip()
        if not tracking_number:
            return {'success': False, 'error': 'missing_tracking_number'}

        env = self._agent_env(user)
        Picking = env['stock.picking']
        # Deux scans simultanes du meme tracking : le second attend le commit
        # du premier, puis voit le doublon (sinon 2 receptions creees).
        _lock(env, 'skybox.receive', tracking_number.lower())

        bag, error = self._find_bag(env, kwargs)
        if error:
            return error
        if bag.skybox_open_state != 'open':
            return {'success': False, 'error': 'bag_closed',
                    'bag': bag.name, 'bag_id': bag.id, 'state': 'closed'}

        # Doublon : tracking deja recu (non annule).
        existing = Picking.search([
            ('picking_type_code', '=', 'incoming'),
            ('tracking_number', '=ilike', tracking_number),
            ('state', '!=', 'cancel'),
        ], limit=1)
        if existing:
            return {'success': False, 'error': 'already_received',
                    'picking_id': existing.id, 'reference': existing.name}

        picking_type = self._receipt_picking_type(user)
        if not picking_type:
            return {'success': False, 'error': 'no_receipt_type'}

        # Reference de reception du bag (WH/IN/00012) ; le colis prend
        # WH/IN/00012-1, -2, -3... Verrou : deux scans simultanes dans le
        # meme bag ne prennent jamais le meme numero.
        reception = bag._skybox_current_reception(picking_type)
        _lock(env, 'skybox.reception', reception.id)
        vals = {
            'name': reception._next_parcel_name(),
            'picking_type_id': picking_type.id,
            'location_id': (picking_type.default_location_src_id.id
                            or env.ref('stock.stock_location_suppliers').id),
            'location_dest_id': picking_type.default_location_dest_id.id,
            'tracking_number': tracking_number,
            'bag': bag.id,
            # Reference commune a tous les colis recus dans ce bag.
            'skybox_reception_id': reception.id,
            'notes': kwargs.get('notes') or False,
            'company_id': picking_type.company_id.id,
        }
        if kwargs.get('courier'):
            vals['courier_id'] = Picking._get_courier(kwargs['courier']).id

        picking = Picking.with_context(
            skybox_history_note="Recu via l'app mobile").create(vals)
        history = picking.history_ids[:1]
        return {
            'success': True,
            'picking_id': picking.id,
            'reference': picking.name,
            'reception': picking.skybox_reception_id.name,
            'reception_id': picking.skybox_reception_id.id,
            'reception_count': picking.skybox_reception_id.parcel_count,
            'tracking_number': picking.tracking_number,
            'bag': bag.name,
            'bag_id': bag.id,
            'agent': user.name,
            'agent_id': user.id,
            'warehouse': picking_type.warehouse_id.name or None,
            'date': fields.Datetime.to_string(history.date),
        }

    @http.route('/skybox/api/bags', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_bags(self, **kwargs):
        """Bags a ranger (app mobile) : bags dont des colis ont ete traites
        par Skybox (Processed) et ne sont pas encore stockes, avec leurs colis.
        L'app l'appelle a l'ouverture de l'ecran et toutes les X secondes ;
        chaque colis se range ensuite avec POST /skybox/api/store.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON (optionnel): {"bag": "BAG001"} ou {"bag_id": 1}
        """
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error
        env = self._agent_env(user)
        bag = None
        if kwargs.get('bag') or kwargs.get('bag_id'):
            try:
                bag, error = self._find_bag(env, kwargs)
            except ValueError:
                error = {'success': False, 'error': 'bag_not_found'}
            if error:
                return error
        bags = env['stock.quant.package']._skybox_bags_to_store(bag)
        return {
            'success': True,
            'count': len(bags),
            'parcels': sum(b['count'] for b in bags),
            'bags': bags,
        }

    @http.route('/skybox/api/bag_list', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_bag_list(self, **kwargs):
        """Verifie si un bag scanne existe dans Odoo (app mobile, ecran
        Reception) avant d'y recevoir des colis.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON attendu: {"bag": "BAG001"}
        Renvoie "exists": true si le bag existe, false sinon, son etat
        ("state": "open" / "closed") et ses colis deja recus ("parcels").
        """
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error
        bag_name = (kwargs.get('bag') or '').strip()
        if not bag_name:
            return {'success': False, 'error': 'missing_bag'}
        env = self._agent_env(user)
        bag = env['stock.quant.package'].search(
            [('name', '=ilike', bag_name)], limit=1)
        if not bag:
            return {'success': True, 'exists': False,
                    'bag': bag_name, 'bag_id': None, 'state': None,
                    'parcels': []}
        return dict(bag._skybox_state_dict(), success=True, exists=True,
                    parcels=bag._skybox_parcels())

    @http.route('/skybox/api/bag/open', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_bag_open(self, **kwargs):
        """Ouvre un bag scanne (app mobile, debut de reception).

        En-tete: Authorization: Bearer <access_token>
        Corps JSON attendu: {"bag": "BAG001"} ou {"bag_id": 1}
        Tous les agents peuvent utiliser tous les bags : un bag deja ouvert
        (par n'importe quel agent) est repris ("already_open") ; un bag ferme,
        quel que soit l'agent qui l'a ferme, peut etre rouvert.
        Un agent n'a qu'un bag ouvert a la fois : "agent_has_open_bag"
        (+ "open_bag") tant qu'il n'a pas ferme l'autre.
        Succes : "parcels" = colis deja recus dans le bag (format /bags).
        """
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error
        env = self._agent_env(user)
        try:
            bag, error = self._find_bag(env, kwargs)
        except ValueError:
            error = {'success': False, 'error': 'bag_not_found'}
        if error:
            return error
        if bag.skybox_open_state == 'processing':
            return dict(bag._skybox_state_dict(), success=False,
                        error='bag_in_processing')
        # Tous les agents peuvent utiliser tous les bags : un bag deja ouvert
        # (par n'importe quel agent) est repris tel quel ; un bag ferme par un
        # autre agent peut etre rouvert.
        if bag.skybox_open_state == 'open':
            return dict(bag._skybox_state_dict(), success=True,
                        already_open=True, parcels=bag._skybox_parcels())
        # Un agent n'a qu'un bag ouvert a la fois : fermer l'autre d'abord
        # (verrou par agent : deux ouvertures simultanees de 2 bags differents).
        _lock(env, 'skybox.bag_open', user.id)
        other = bag._skybox_other_open_bag(user)
        if other:
            return dict(bag._skybox_state_dict(), success=False,
                        error='agent_has_open_bag',
                        open_bag=other.name, open_bag_id=other.id,
                        open_bag_opened_at=fields.Datetime.to_string(
                            other.skybox_opened_at) or None)
        bag._skybox_open(self._receipt_picking_type(user))
        return dict(bag._skybox_state_dict(), success=True, already_open=False,
                    parcels=bag._skybox_parcels())

    @http.route('/skybox/api/bag/close', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_bag_close(self, **kwargs):
        """Ferme un bag (app mobile, fin de reception). Seul un bag ferme
        peut etre traite par Skybox.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON attendu: {"bag": "BAG001"} ou {"bag_id": 1}
        """
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error
        env = self._agent_env(user)
        try:
            bag, error = self._find_bag(env, kwargs)
        except ValueError:
            error = {'success': False, 'error': 'bag_not_found'}
        if error:
            return error
        if bag.skybox_open_state == 'closed':
            return dict(bag._skybox_state_dict(), success=True,
                        already_closed=True)
        if bag.skybox_open_state == 'processing':
            return dict(bag._skybox_state_dict(), success=False,
                        error='bag_in_processing')
        bag._skybox_close()
        return dict(bag._skybox_state_dict(), success=True, already_closed=False)

    @http.route('/skybox/api/store', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_store(self, **kwargs):
        """Range les colis d'un bag dans leurs emplacements (app mobile).

        L'app recupere les bags a ranger via POST /skybox/api/bags, puis
        renvoie ici chaque colis avec son emplacement.
        En-tete: Authorization: Bearer <access_token>  (-> agent de l'action)
        Corps JSON attendu:
            {"bag": "BAG001",
             "parcels": [{"tracking_number": "...", "location": "Zone A1"},
                         {"tracking_number": "...", "location_id": 18}]}
        (un seul colis : {"bag", "tracking_number", "location"} accepte)
        "location" = code-barres, nom complet ou nom de l'emplacement.
        Le colis (encore dans le bag, statut Receipt ou Processed par Skybox)
        passe en Stored ; enregistre dans l'historique avec l'agent.
        Seule cette route fait passer un colis en Stored.
        """
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error

        env = self._agent_env(user)
        bag, error = self._find_bag(env, kwargs)
        if error:
            return error

        parcels = kwargs.get('parcels')
        if parcels is None and kwargs.get('tracking_number'):
            parcels = [kwargs]
        if not isinstance(parcels, list) or not parcels:
            return {'success': False, 'error': 'missing_parcels'}

        results = []
        for item in parcels:
            item = item if isinstance(item, dict) else {}
            result = self._store_parcel(env, bag, item)
            result['tracking_number'] = (
                result.get('tracking_number')
                or (item.get('tracking_number') or '').strip() or None)
            results.append(result)

        # Recalcul de l'emplacement des colis traites (suivi dans le chatter)
        # au nom de l'agent, pas de l'utilisateur public de la requete.
        env.flush_all()
        stored = [r for r in results if r['success']]
        return {
            'success': len(stored) == len(results),
            'bag': bag.name,
            'bag_id': bag.id,
            'agent': user.name,
            'agent_id': user.id,
            'date': fields.Datetime.to_string(fields.Datetime.now()),
            'count': len(results),
            'stored': len(stored),
            'failed': len(results) - len(stored),
            'parcels': results,
        }

    def _store_parcel(self, env, bag, item):
        """Range un colis du bag ; retourne son resultat (dict)."""
        tracking_number = (item.get('tracking_number') or '').strip()
        if not tracking_number:
            return {'success': False, 'error': 'missing_tracking_number'}
        try:
            location, error = self._find_location(env, item)
        except ValueError:
            location, error = None, {'success': False,
                                     'error': 'location_not_found'}
        if error:
            return error

        Picking = env['stock.picking']
        base = [('picking_type_code', '=', 'incoming'),
                ('tracking_number', '=ilike', tracking_number),
                ('state', '!=', 'cancel')]
        # Le colis doit etre dans le bag scanne : sinon l'app est prevenue
        # (avec l'endroit ou il se trouve vraiment).
        pickings = Picking.search(base + [('bag', '=', bag.id)])
        if not pickings:
            other = Picking.search(base, order='id desc', limit=1)
            if not other:
                return {'success': False, 'error': 'parcel_not_found',
                        'tracking_number': tracking_number,
                        'message': "Colis %s introuvable." % tracking_number}
            stored = other.skybox_status == 'stored'
            return {
                'success': False,
                'error': 'parcel_not_in_bag',
                'tracking_number': other.tracking_number,
                'bag': bag.name,
                'current_bag': other.bag.name or None,
                'current_location': other.location_dest_id.complete_name
                if stored else None,
                'message': "Le colis %s n'est pas dans le bag %s%s." % (
                    other.tracking_number, bag.name,
                    " (il est dans le bag %s)" % other.bag.name if other.bag
                    else " (déjà stocké dans %s)" % other.location_dest_id.complete_name
                    if stored else ""),
            }

        pickings.write({
            'location_dest_id': location.id,
            'skybox_status': 'stored',
        })
        note = "Stocke via l'app mobile"
        pickings._log_history('stored', location=location, bag=bag, note=note)
        pickings._skybox_store_movement(location, bag=bag, note=note)
        return {
            'success': True,
            'tracking_number': pickings[0].tracking_number,
            'location': location.complete_name,
            'location_id': location.id,
            'orders': [{
                'picking_id': p.id,
                'reference': p.name,
                'client': p.client_id.name or None,
            } for p in pickings],
        }

    @http.route('/skybox/api/transfer', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_transfer(self, **kwargs):
        """Deplace des colis stockes d'un emplacement vers un autre (app
        mobile), comme le bouton Transferer de la reception.

        En-tete: Authorization: Bearer <access_token>  (-> agent de l'action)
        Corps JSON attendu:
            {"parcels": [
                {"tracking_number": "...", "location": "Zone B1",
                 "from_location": "Zone A2"},
                {"tracking_number": "...", "location_id": 19}]}
        (un seul colis : {"tracking_number", "location"} accepte)
        "location" / "location_id" = nouvel emplacement ;
        "from_location" / "from_location_id" (optionnel) = emplacement scanne
        par l'agent, verifie contre l'emplacement actuel du colis.
        Seuls les colis Stored se transferent ; mouvement LOCATION_TRANSFER
        envoye a Skybox et ligne d'historique avec l'agent.
        """
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error

        parcels = kwargs.get('parcels')
        if parcels is None and kwargs.get('tracking_number'):
            parcels = [kwargs]
        if not isinstance(parcels, list) or not parcels:
            return {'success': False, 'error': 'missing_parcels'}

        env = self._agent_env(user)
        results = []
        for item in parcels:
            item = item if isinstance(item, dict) else {}
            result = self._transfer_parcel(env, item)
            result['tracking_number'] = (
                result.get('tracking_number')
                or (item.get('tracking_number') or '').strip() or None)
            results.append(result)

        # Recalcul de l'emplacement des colis traites (suivi dans le chatter :
        # ancien -> nouvel emplacement) au nom de l'agent.
        env.flush_all()
        done = [r for r in results if r['success']]
        return {
            'success': len(done) == len(results),
            'agent': user.name,
            'agent_id': user.id,
            'date': fields.Datetime.to_string(fields.Datetime.now()),
            'count': len(results),
            'transferred': len(done),
            'failed': len(results) - len(done),
            'parcels': results,
        }

    @http.route('/skybox/api/transfer/check', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_transfer_check(self, **kwargs):
        """Verifie, au scan d'un colis, qu'il est bien dans l'emplacement
        source scanne par l'agent (app mobile, avant /skybox/api/transfer).
        Aucune ecriture.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON attendu:
            {"tracking_number": "...", "from_location": "Zone A2"}
        ("from_location_id" accepte a la place de "from_location")
        Erreurs : missing_tracking_number, missing_from_location,
        from_location_not_found, parcel_not_found, parcel_not_stored,
        wrong_from_location (avec l'emplacement actuel du colis).
        """
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error
        if not (kwargs.get('from_location') or kwargs.get('from_location_id')):
            return {'success': False, 'error': 'missing_from_location'}

        env = self._agent_env(user)
        picking, location, error = self._check_parcel_location(env, kwargs)
        if error:
            error['tracking_number'] = (
                picking.tracking_number if picking
                else (kwargs.get('tracking_number') or '').strip() or None)
            return error
        return {
            'success': True,
            'tracking_number': picking.tracking_number,
            'location': location.complete_name or None,
            'location_id': location.id or None,
            'picking_id': picking.id,
            'reference': picking.name,
            'client': picking.client_id.name or None,
        }

    def _check_parcel_location(self, env, item):
        """Colis stocke par "tracking_number", verifie contre l'emplacement
        scanne "from_location" / "from_location_id" (si fourni).
        Retourne (reception, emplacement actuel, None) ou
        (reception ou None, emplacement ou None, erreur)."""
        tracking_number = (item.get('tracking_number') or '').strip()
        if not tracking_number:
            return None, None, {'success': False,
                                'error': 'missing_tracking_number'}

        picking = env['stock.picking'].search([
            ('picking_type_code', '=', 'incoming'),
            ('tracking_number', '=ilike', tracking_number),
            ('state', '!=', 'cancel'),
        ], order='id desc', limit=1)
        if not picking:
            return None, None, {'success': False, 'error': 'parcel_not_found'}
        old_location = picking.location_dest_id
        if picking.skybox_status != 'stored':
            return picking, old_location, {
                'success': False, 'error': 'parcel_not_stored',
                'status': picking.skybox_status or None}

        if item.get('from_location') or item.get('from_location_id'):
            try:
                from_location, error = self._find_location(env, {
                    'location': item.get('from_location'),
                    'location_id': item.get('from_location_id'),
                })
            except ValueError:
                from_location, error = None, {'success': False,
                                              'error': 'location_not_found'}
            if error:
                return picking, old_location, dict(
                    error, error='from_location_not_found')
            if from_location != old_location:
                return picking, old_location, {
                    'success': False, 'error': 'wrong_from_location',
                    'scanned_location': from_location.complete_name,
                    'scanned_location_id': from_location.id,
                    'current_location': old_location.complete_name or None,
                    'current_location_id': old_location.id or None}
        return picking, old_location, None

    def _transfer_parcel(self, env, item):
        """Transfere un colis stocke ; retourne son resultat (dict)."""
        if not (item.get('tracking_number') or '').strip():
            return {'success': False, 'error': 'missing_tracking_number'}
        try:
            location, error = self._find_location(env, item)
        except ValueError:
            location, error = None, {'success': False,
                                     'error': 'location_not_found'}
        if error:
            return error

        picking, old_location, error = self._check_parcel_location(env, item)
        if error:
            return error
        if location == old_location:
            return {'success': False, 'error': 'same_location',
                    'current_location': old_location.complete_name}

        picking.location_dest_id = location
        picking._skybox_movement(
            'LOCATION_TRANSFER', location._skybox_position(),
            old_location._skybox_position() if old_location else None)
        picking._log_history(
            'moved', location=location,
            note="De %s vers %s (app mobile)" % (
                old_location.display_name or '/', location.display_name))
        return {
            'success': True,
            'tracking_number': picking.tracking_number,
            'from_location': old_location.complete_name or None,
            'from_location_id': old_location.id or None,
            'location': location.complete_name,
            'location_id': location.id,
            'picking_id': picking.id,
            'reference': picking.name,
            'client': picking.client_id.name or None,
        }

    # ------------------------------------------------------------------
    # Track order (meme recherche que le menu Track order)
    # ------------------------------------------------------------------
    TRACK_FILTERS = {
        'skybill': 'skybill',
        'tracking_number': 'tracking_numbers',
        'suite_number': 'suite_number',
        'order': 'name',
        'client': 'partner_id.name',
        'express_tracking_number': 'express_tracking',
    }
    TRACK_PHASES = {
        'prealerte': "Prealerte", 'reception': "Recu",
        'parcel': "Traite", 'order': "En preparation",
    }

    @http.route('/skybox/api/track', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_track(self, **kwargs):
        """Track order : retrouve un colis / un ordre par Skybill, tracking,
        suite, n° d'ordre ou nom du client (prealertes, receptions, colis
        traites, ordres de preparation en cours ; chacun une seule fois, a
        son etape actuelle). Les ordres expedies / annules n'y sont pas.

        En-tete: Authorization: Bearer <access_token>
        Corps JSON (au moins un critere, 2 caracteres minimum) :
            {"q": "<texte libre : Skybill, tracking, suite, ordre ou client>"}
        ou par champ (combinables) :
            {"skybill": "SB-2026-...", "tracking_number": "MED555",
             "suite_number": "SUITE-...", "order": "PO-2026-...",
             "client": "abdo", "express_tracking_number": "3023650251439"}
        Options : "limit" (defaut 50, max 200).
        Recherche partielle, sans tenir compte des majuscules.
        """
        user, error = self._agent(kwargs, 'any')
        if error:
            return error
        env = self._agent_env(user)
        domain = []
        criteria = {}
        # Batches (vagues de picking) : seulement quand on cherche le batch
        # lui-meme (q / order = son nom) ; sinon ordres Skybox, colis,
        # receptions et prealertes (pas de doublon colis/batch).
        batch_name = ((kwargs.get('q') or kwargs.get('search') or kwargs.get('order')
                       or '').strip())
        if batch_name:
            domain = ['|', '|', ('order_id', '=', False), ('order_id.is_batch', '=', False),
                      '&', ('order_id.is_batch', '=', True), ('name', 'ilike', batch_name)]
        else:
            domain = ['|', ('order_id', '=', False), ('order_id.is_batch', '=', False)]
        query = (kwargs.get('q') or kwargs.get('search') or '').strip()
        if query:
            criteria['q'] = query
            # + le Skybill propre de chaque colis d'un ordre (SB-...).
            domain += ['|', ('search_text', 'ilike', query),
                       ('order_id.line_ids.skybill_number', 'ilike', query)]
        for key, field in self.TRACK_FILTERS.items():
            value = (kwargs.get(key) or '').strip()
            if value:
                criteria[key] = value
                if key == 'skybill':
                    domain += ['|', (field, 'ilike', value),
                               ('order_id.line_ids.skybill_number', 'ilike', value)]
                else:
                    domain.append((field, 'ilike', value))
        if not criteria:
            return {'success': False, 'error': 'missing_search',
                    'message': "Donnez q, skybill, tracking_number, "
                               "suite_number, order ou client."}
        if any(len(v) < 2 for v in criteria.values()):
            return {'success': False, 'error': 'search_too_short',
                    'message': "2 caracteres minimum par critere."}
        try:
            limit = max(1, min(int(kwargs.get('limit') or 50), 200))
        except (TypeError, ValueError):
            limit = 50
        Track = env['skybox.track']
        total = Track.search_count(domain)
        results = [self._track_dict(row) for row in Track.search(domain, limit=limit)]
        return {
            'success': True,
            'criteria': criteria,
            'count': len(results),
            'total': total,
            'results': results,
        }

    def _track_dict(self, row):
        data = {
            'phase': row.kind,
            'phase_label': self.TRACK_PHASES.get(row.kind, row.kind),
            'progress': row.progress,
            'reference': row.name or None,
            'tracking_numbers': row.tracking_numbers or None,
            'client': row.partner_id.name or None,
            'suite_number': row.suite_number or None,
            'skybill': row.skybill or None,
            'express_tracking': row.express_tracking or None,
            'picker': row.agent_id.name or None,
            'packed_by': row.packed_by or None,
            'status': row.status or None,
            'state': row.state or None,
            'location': row.location or None,
            'parcel_count': row.parcel_count,
            'date': fields.Datetime.to_string(row.date) if row.date else None,
            'order_id': row.order_id.id or None,
            'parcel_id': row.parcel_id.id or None,
            'picking_id': row.picking_id.id or None,
            'prealerte_id': row.prealerte_id.id or None,
        }
        order = row.order_id
        if order:
            data['is_batch'] = order.is_batch
            lines = order.line_ids
            if order.is_group:
                lines = order.child_ids.filtered(
                    lambda c: c.state != 'cancelled').line_ids
            data.update(
                order_type=order.order_type or None,
                express_tracking_numbers=order.express_tracking_number or None,
                parcels=[{
                    'tracking_number': line.tracking_number or None,
                    'skybill': line.skybill_number or line.parcel_id.skybill_number or None,
                    'order': (line.source_order_id or line.order_id).name,
                    'piece': (line.source_line_id or line).express_piece_label or None,
                    'pick_state': line.pick_state or None,
                    'place': line.current_place or None,
                    'weight': line.weight,
                    # Ligne de batch : le suivi est sur le colis de l'ordre Skybox.
                    'express_tracking_number': (line.source_line_id or line).express_tracking_display or None,
                    'packed': bool(line.batch_left) if order.is_batch else None,
                } for line in lines])
        return data

    # ------------------------------------------------------------------
    # Put away : chargement d'un bag PUTAWAY, puis rangement (/store)
    # ------------------------------------------------------------------
    def _putaway_bag(self, env, kwargs):
        """(bag, None) ou (None, erreur). Tout type de bag est accepte
        (PUTAWAY, PROCESSING...), pour tous les agents."""
        return self._find_bag(env, kwargs)

    def _putaway_content(self, bag):
        """Tous les colis du bag (Receipt ou Processed), sans aucun filtre."""
        parcels = bag._skybox_bag_contents()
        return {'bag': bag.name, 'bag_id': bag.id, 'count': len(parcels), 'parcels': parcels}

    @http.route('/skybox/api/putaway', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_putaway(self, **kwargs):
        """Contenu d'un bag de put away (colis traites a ranger).
        Corps : {"bag": "PUTAWAY-01"}."""
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error
        bag, error = self._putaway_bag(self._agent_env(user), kwargs)
        if error:
            return error
        return dict(self._putaway_content(bag), success=True)

    @http.route('/skybox/api/putaway/load', type='json', auth='public',
                methods=['POST'], csrf=False)
    def api_putaway_load(self, **kwargs):
        """Met un colis traite par Skybox dans un bag de put away (avant de le
        ranger). Corps : {"bag": "PUTAWAY-01", "tracking_number": "MED555"}.
        Le colis quitte son bag (processing...) ; Skybox est prevenu
        (mouvement BAG_TRANSFER) ; historique de la reception. Ensuite :
        /skybox/api/store avec ce bag pour le ranger dans son emplacement."""
        user, error = self._agent(kwargs, 'agent')
        if error:
            return error
        env = self._agent_env(user)
        bag, error = self._putaway_bag(env, kwargs)
        if error:
            return error
        tracking = (kwargs.get('tracking_number') or kwargs.get('code') or '').strip()
        if not tracking:
            return {'success': False, 'error': 'missing_tracking_number'}
        # Double scan : la seconde requete attend la premiere puis voit le
        # colis deja charge (sans erreur, sans 2e mouvement).
        _lock(env, 'skybox.putaway', tracking.lower())
        picking = env['stock.picking'].search([
            ('picking_type_code', '=', 'incoming'),
            ('tracking_number', '=ilike', tracking),
            ('state', '!=', 'cancel'),
        ], order='id desc', limit=1)
        if not picking:
            return dict(self._putaway_content(bag), success=False,
                        error='parcel_not_found', tracking_number=tracking)
        # Aucune restriction : tout colis (Receipt, Processed, Stored...) peut
        # etre charge. Un colis deja stocke revient dans le bag (a re-ranger).
        if picking.skybox_status not in ('receipt', 'processed'):
            parcel_rec = env['skybox.parcel'].search(
                [('tracking_number', '=ilike', tracking)], limit=1)
            picking.skybox_status = (
                'processed' if parcel_rec.result == 'PROCESSED' else 'receipt')
        source = picking.bag
        if source != bag:
            parcel = env['skybox.parcel'].search(
                [('tracking_number', '=ilike', tracking)], order='id desc', limit=1)
            if parcel:
                # Bag de destination change a la main : BAG_TRANSFER vers
                # Skybox + reception deplacee + historique (skybox.parcel).
                parcel.destination_bag_id = bag
            if picking.bag != bag:
                picking.bag = bag
                picking._log_history('moved', bag=bag, note="Put away : bag %s -> %s" % (
                    source.name or '-', bag.name))
        env.flush_all()
        return dict(self._putaway_content(bag), success=True,
                    loaded={'tracking_number': picking.tracking_number,
                            'reference': picking.name,
                            'client': picking.client_id.name or None,
                            'from_bag': source.name or None,
                            'already_in_bag': source == bag})
