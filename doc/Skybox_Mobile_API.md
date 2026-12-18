# Skybox – Mobile API (Odoo)

Reference for the mobile app (receiving agents, pickers, packers).
State of the code: 2026-12-04.

---

## 0. General rules

### Calling convention
All endpoints are **Odoo JSON routes**, called with `POST` and a JSON-RPC envelope.

```http
POST https://<odoo-host>/skybox/api/<endpoint>
Content-Type: application/json
Authorization: Bearer <access_token>

{"jsonrpc": "2.0", "params": { ...body... }}
```

The answer is inside `result`:

```json
{"jsonrpc": "2.0", "id": null, "result": {"success": true, "...": "..."}}
```

> Without the `params` wrapper the body is ignored by Odoo.

### Errors
Business errors always come back as a normal answer (HTTP 200):

```json
{"success": false, "error": "<code>", "message": "optional human text"}
```

Errors possible on **every** endpoint:

| error | meaning | what the app does |
|---|---|---|
| `invalid_token` | token missing, expired or revoked | go back to login |
| `access_denied` | the user's roles do not open this endpoint (see Roles) | show "not allowed" (do not log out) |

### Roles
Roles are **checkboxes** on the Odoo user (Settings → Users → Skybox): a user can have several roles.

| role | endpoints it opens |
|---|---|
| `agent` | reception (§2), put away & store (§3), transfer (§4) |
| `picker` | picking (§5); a user with Picker ticked enters the **order assignment loop** |
| `packer` | packing (§6, §7) |
| `manager` | **everything** |
| `admin` | **everything** (Admin includes all the other roles) |

Track (§8) is open to any Skybox role.
An endpoint the user's roles do not open answers `access_denied`.

`/login` and `/me` return:
```json
{"role": "agent", "roles": ["agent", "packer"]}
```
- `roles`: every role ticked, highest first → **use this list** to show the app menus.
- `role`: the highest role only (kept for older app versions).

### Bags and locations
- **Bag**: `"bag": "PROCESSING-01"` (name, case ignored) or `"bag_id": 12`. Every bag type is accepted everywhere.
- **Location**: `"location": "<barcode, full name or name>"` or `"location_id": 18`.

---

## 1. Session

### `POST /skybox/api/login` — no token
Body:
```json
{"api_key": "<key of type Login>", "email": "agent@company.com", "password": "..."}
```
(`"login"` is accepted instead of `"email"`; the key can also be sent in header `X-API-KEY`.)

Result:
```json
{"success": true, "access_token": "…", "expiry": "2026-12-09 10:00:00",
 "uid": 7, "name": "Agent 1", "login": "agent1", "email": "…", "role": "agent", "roles": ["agent"]}
```
Errors: `invalid_api_key`, `missing_credentials`, `invalid_credentials`, `too_many_attempts` (+ `retry_after` seconds).

Users with **Picker** ticked (Admin includes Picker) enter the **order assignment loop** at login.

### `POST /skybox/api/me`
Body `{}` → the user of the token.

### `POST /skybox/api/logout`
Body `{}` → revokes the token.

---

## 2. Reception (role: agent)

**Flow:** scan bag → open bag → scan each parcel → close bag.
All parcels received during one bag opening share **one reception reference** (standard Odoo number, e.g. `WH/IN/00012`). Each parcel has its own sub-number (`WH/IN/00012-1`, `-2`, …).
Closing the bag closes the reference; reopening the bag always starts a **new** reference.

### `POST /skybox/api/bag_list` — check the scanned bag
Body: `{"bag": "BAG001"}`
```json
{"success": true, "exists": true, "bag": "BAG001", "bag_id": 3,
 "state": "closed", "count": 0,
 "reception": "WH/IN/00011", "reception_id": 5, "parcels": [ ... ]}
```
`exists: false` → the bag is not in Odoo (bags are created in Odoo only).
This endpoint takes the bag **name** only (`bag_id` is not read). Error: `missing_bag`.

### `POST /skybox/api/bag/open`
Body: `{"bag": "BAG001"}`
```json
{"success": true, "already_open": false, "bag": "BAG001", "state": "open",
 "reception": "WH/IN/00012", "reception_id": 6, "parcels": []}
```
- Any agent can open any bag; a bag already open is taken over (`already_open: true`).
- Errors: `bag_not_found`, `bag_in_processing` (Skybox is processing it), `agent_has_open_bag` (+ `open_bag`: the agent must close his other bag first).

### `POST /skybox/api/receive` — scan one parcel
Body:
```json
{"tracking_number": "1Z999AA10123456784", "bag": "BAG001",
 "courier": "DHL", "notes": "box damaged"}
```
(`courier`, `notes` optional)
```json
{"success": true, "picking_id": 45, "reference": "WH/IN/00012-3",
 "reception": "WH/IN/00012", "reception_id": 6, "reception_count": 3,
 "tracking_number": "1Z999AA10123456784", "bag": "BAG001",
 "agent": "Agent 1", "warehouse": "WH", "date": "2026-12-02 09:15:00"}
```
`reception_count` = parcels already in this reception → show it as the counter.
Errors: `missing_tracking_number`, `bag_not_found`, `bag_closed` (open it first), `already_received` (+ `picking_id`, `reference`), `no_receipt_type`.

### `POST /skybox/api/bag/close`
Body: `{"bag": "BAG001"}` → `{"success": true, "state": "closed", ...}`.
Only a closed bag can be processed by Skybox. The reception reference is closed with it.
Already closed → `success: true, already_closed: true`. Errors: `bag_not_found`, `bag_in_processing`.

**After reception (in Odoo, not mobile):** the office matches each tracking with its backoffice prealerte (button *Match Prealertes* / hourly automatic run).

---

## 3. Put away & store (role: agent)

**Flow:** scan the bag (e.g. `PROCESSING-01`) → Odoo returns its parcels → for each parcel scan the parcel then its location → the parcel is stored.
There is **no putaway bag**: parcels are stored straight from the bag they are in.

```
SCAN BAG PROCESSING-01  →  /putaway   (list of parcels to store)
   ├── scan parcel MED555  → scan location BIN-04  →  /store
   ├── scan parcel 1Z999…  → scan location BIN-07  →  /store
   └── list empty → next bag
```

### 3.1 `POST /skybox/api/putaway` — scan the bag, get its parcels
Body: `{"bag": "PROCESSING-01"}`
```json
{"success": true, "bag": "PROCESSING-01", "bag_id": 12, "count": 2,
 "parcels": [{"tracking_number": "MED555", "reference": "WH/IN/00012-1",
              "reception": "WH/IN/00012", "client": "…", "status": "processed", "...": "..."},
             {"tracking_number": "1Z999…", "reference": "WH/IN/00012-2",
              "reception": "WH/IN/00012", "client": "…", "status": "processed", "...": "..."}]}
```
Show `parcels` as the list of parcels **to store** and `count` as the counter.
Errors: `bag_not_found`.

### 3.2 `POST /skybox/api/store` — store a parcel in a location
For each parcel: scan the parcel, scan the location, then send them with the **same bag** as in 3.1.

One parcel:
```json
{"bag": "PROCESSING-01", "tracking_number": "MED555", "location": "BIN-04"}
```
Several parcels at once:
```json
{"bag": "PROCESSING-01",
 "parcels": [{"tracking_number": "MED555", "location": "BIN-04"},
             {"tracking_number": "1Z999…", "location_id": 18}]}
```
Answer:
```json
{"success": true, "bag": "PROCESSING-01", "count": 2, "stored": 2, "failed": 0,
 "parcels": [{"success": true, "tracking_number": "MED555",
              "location": "WH/Stock/ZONE-A/A01/R03/BIN-04", "location_id": 18,
              "orders": [{"picking_id": 45, "reference": "WH/IN/00012-1", "client": "…"}]}]}
```
- Each parcel has its own `success`: `true` → remove it from the list (or tick it).
- The parcel becomes **Stored**; Skybox receives a STORED movement (from the bag to the location).
- The parcel **must be in the scanned bag**. Otherwise it is refused with `parcel_not_in_bag`:
  ```json
  {"success": false, "error": "parcel_not_in_bag", "tracking_number": "MED555",
   "bag": "PROCESSING-01", "current_bag": "PROCESSING-02", "current_location": null,
   "message": "Le colis MED555 n'est pas dans le bag PROCESSING-01 (il est dans le bag PROCESSING-02)."}
  ```
  `current_bag` / `current_location` say where the parcel really is (location only if already stored). Show `message` to the agent.
- Per-parcel errors: `parcel_not_in_bag`, `parcel_not_found`, `location_not_found`, `missing_tracking_number`.
- Tip: the app can warn right at the parcel scan by checking the tracking against the list from 3.1, before asking for the location.

When the list is empty, scan the next bag.

### 3.3 `POST /skybox/api/bags` — bags waiting to be stored
Body `{}` (or `{"bag": "…"}`) → bags containing parcels not stored yet (useful to show "what is left to put away").
```json
{"success": true, "count": 2, "parcels": 5,
 "bags": [{"bag": "PROCESSING-01", "bag_id": 12, "state": "closed", "count": 3, "parcels": [ ... ]}]}
```
`count` = number of bags, `parcels` (top level) = total parcels left.

> `/skybox/api/putaway/load` (loading parcels into a putaway bag) is **no longer used** by the app.

---

## 4. Transfer between locations (role: agent)

### `POST /skybox/api/transfer/check` — verify (no write)
Body: `{"tracking_number": "…", "from_location": "Zone A2"}`
`from_location` (or `from_location_id`) is **required** here.
```json
{"success": true, "tracking_number": "…", "location": "WH/Stock/Zone A2", "location_id": 18,
 "picking_id": 45, "reference": "WH/IN/00012-1", "client": "…"}
```
Errors: `missing_from_location`, `missing_tracking_number`, `parcel_not_found`, `parcel_not_stored` (+ `status`), `from_location_not_found`, `wrong_from_location` (+ `scanned_location`, `current_location`).

### `POST /skybox/api/transfer`
Body:
```json
{"parcels": [{"tracking_number": "…", "location": "Zone B1", "from_location": "Zone A2"}]}
```
Only **Stored** parcels. Skybox receives a LOCATION_TRANSFER movement.
Answer: `count`, `transferred`, `failed` and one result per parcel in `parcels` (`from_location`, `location`, …).
Per-parcel errors: the ones of `/transfer/check` + `location_not_found` (new location), `same_location`.

---

## 5. Picking (role: picker)

**Before picking (automatic):** Skybox sends a preparation order to Odoo; the assignment loop gives it to a connected picker.

**Flow:** get my orders → go to each parcel's place → scan each parcel → order becomes Picked.

### `POST /skybox/api/orders` — my orders (call every minute)
Body `{}` or `{"state": "new"}`. This call is also the **heartbeat** that keeps the picker in the assignment loop.

```json
{"success": true, "count": 1, "orders": [{
  "order_id": 12, "order": "PO-0012", "reference": "…", "skybill_number": "…", "state": "new",
  "state_label": "Nouveau", "client": "…", "suite_number": "…",
  "total_parcels": 3, "picked_parcels": 0, "total_weight": 3.6, "cancel_requested": false,
  "next_steps": ["picking", "picked", "packed", "ready"],
  "ship_to": {"name": "…", "phone": "…", "address": "…", "city": "…", "country": "…"},
  "lines": [{
    "line_id": 55, "tracking_number": "1Z999…", "skybill_number": "…",
    "current_place": "PROCESSING-01",
    "wh_location": "PROCESSING-01",
    "wh_location_id": null,
    "wh_bag": "PROCESSING-01",
    "bag": "PROCESSING-01",
    "location": "…", "zone": "…", "aisle": "…", "rack": "…",
    "weight": 1.2, "fragile": false, "pick_state": null, "parcel_state": "…"
  }]
}]}
```

**Where must the picker go?**

| field | meaning |
|---|---|
| `current_place` | where the parcel is **now**: bag code (`PROCESSING-01`) or bin full name (`WH/Stock/Zone A1`) |
| `wh_location_id` | set **only** if the parcel is stored in a bin |
| `wh_location` | bin full name if stored, otherwise the bag code |
| `wh_bag` | bag the parcel is in (usually null when it is in a bin) |
| `location`, `zone`, `aisle`, `rack` | position sent by Skybox (can be outdated); `location` falls back to `current_place` |

`order` is the **Skybox order number** to show; `order_id` is the id to send back. `state_label` is French (show it, but test `state`).
For a **batch** (picking wave), `next_steps` only contains `picking` / `picked`.

Rule: `wh_location_id` set → go to bin `wh_location`; otherwise → go to bag `wh_bag`.
Bag codes are always sent in capitals, without any prefix.

### `POST /skybox/api/order` — one order
Body `{"order_id": 12}` (or `{"order": "PO-0012"}`, the order number or its Odoo reference) → same format.
Errors: `missing_order`, `order_not_found`, `not_your_order`.

### `POST /skybox/api/order/scan` — scan one parcel
Body:
```json
{"order_id": 12, "tracking_number": "1Z999…", "pick_state": "PICKED", "bag": "PICKING-01"}
```
- `pick_state`: `PICKED` | `MISSING` | `DAMAGED`.
- `bag` (optional): the bag the picker puts the parcel in (any bag type), used only for `PICKED` / `DAMAGED`. Without `bag`, the parcel stays in the bag it was taken from.
- First scan: order New → Picking. All parcels scanned: order → **Picked** automatically.
- Skybox receives a PICKING movement (from the real place to the PICKING zone).

Errors: `order_not_found`, `not_your_order` (order assigned to another picker; managers/admins can scan any order), `missing_tracking_number`, `parcel_not_in_order`, `order_not_in_picking`, `cancel_requested`, `invalid_pick_state`, `bag_not_found`, `bag_refused`.

### `POST /skybox/api/order/step` — force a step
Body:
```json
{"order_id": 12, "step": "picked",
 "parcels": [{"tracking_number": "…", "pick_state": "MISSING"}]}
```
`step`: `picking` | `picked` | `packed` | `ready`. At `picked`, unscanned parcels become PICKED.
Each order is processed alone: on error nothing changes on that order, the others continue. Answer: `count`, `done`, `failed`, `orders` (one result each).
Errors: `missing_orders`, `order_not_found`, `not_your_order`, `invalid_step`, `invalid_parcels`, `step_not_allowed`, `step_refused` (+ `message`), `express_failed`, and the scan errors of the `parcels` list.
Several orders: `{"orders": [{...}, {...}]}`.

---

## 6. Packing – old flow (still works, role: packer)

### `POST /skybox/api/pack/bag` — scan the bag
Body: `{"bag": "PICKING-01"}`
```json
{"success": true, "bag": "PICKING-01", "count": 3, "remaining": 2,
 "parcels": [{"parcel": "1Z999…", "skybill": "…", "piece": "1/2", "order_id": 12,
              "order": "PO-0012", "client": "…", "order_state": "picked",
              "weight": 1.2, "sent": false, "tracking_number": null}]}
```
Errors: `bag_not_found`, `bag_empty`.

### `POST /skybox/api/pack` — pack one parcel
Body:
```json
{"bag": "PICKING-01", "code": "<skybill or tracking>", "carton_code": "CTN-0001"}
```
Creates the Express shipment and **prints its label on the packer's printer**.
The order becomes Packed when all its parcels are sent.
Errors: `missing_code`, `parcel_not_in_bag`, `order_not_found`, `pack_refused`, `express_failed`.

### Cartons
| endpoint | body | effect |
|---|---|---|
| `/skybox/api/order/carton` | `{"code": "<parcel or order>", "carton_code": "CTN-0001"}` | packed parcel(s) → carton → Ready to ship (`""` removes) |
| `/skybox/api/carton` | `{"carton": "CTN-0001"}` | carton content |
| `/skybox/api/carton/add` | `{"carton": "…", "code": "…"}` | add a **packed** parcel (carton created on first scan) |
| `/skybox/api/carton/remove` | `{"carton": "…", "code": "…"}` | remove a parcel |
| `/skybox/api/carton/close` | `{"carton": "…"}` (optional `"weight_kg": 12.4`) | close and send to the backoffice; weight calculated if not sent (see 7.5) |
| `/skybox/api/carton/reopen` | `{"carton": "…"}` | reopen |

Carton answer:
```json
{"success": true, "carton_id": 42, "carton": "CTN-0001", "closed": false,
 "weight_kg": null, "count": 3,
 "parcels": [{"parcel": "…", "skybill": "…", "order": "PO-0012",
              "express_tracking_number": "…", "status": "ready"}],
 "backoffice": {"state": "pending", "status": null, "bag_number": null}}
```

---

## 7. Packing – NEW flow: carton → bags → parcels (role: packer)

**Flow:** new carton → open a bag in it → scan the bag's parcels (each scan prints the Express label) → close the bag → next bag… → close the carton.

```
CARTON CTN-00042
 ├── BAG PICKING-01     open → scan, scan, scan → close
 ├── BAG PROCESSING-01  open → scan → close
 └── close carton  (weight calculated, sent to backoffice)
```

Rules:
- One carton can hold **many bags**; only **one bag open at a time** in a carton.
- A scanned parcel must be in the open bag.
- Parcels of one bag can go into **several cartons** (carton full → close it, new carton, open the same bag again).
- Closing a bag with unscanned parcels needs `"force": true` (they stay in the bag).
- Closing the carton closes its open bag automatically.
- The carton weight is **calculated** from the parcels' weights (send `weight_kg` only to override).
- Every carton endpoint (except `/carton/new`) can answer `missing_carton_code`, `carton_not_found`, or `carton_refused` (+ `message`). Error answers also contain the carton state (`bags`, `current_bag`, `parcels`) when the carton exists.

### 7.1 `POST /skybox/api/carton/new`
Body `{}`
```json
{"success": true, "carton_id": 42, "carton": "CTN-00042", "state": "open",
 "closed": false, "count": 0, "bags": [], "current_bag": null, "parcels": []}
```

### 7.2 `POST /skybox/api/carton/bag/open`
Body `{"carton": "CTN-00042", "bag": "PICKING-01"}`
```json
{"success": true, "carton": "CTN-00042", "resumed": false, "count": 0,
 "current_bag": {"bag": "PICKING-01", "state": "open",
                 "expected": 3, "scanned": 0, "remaining": 3,
                 "parcels": [{"parcel": "1Z999…", "skybill": "…", "order": "PO-0012",
                              "client": "…", "weight": 1.2, "scanned": false,
                              "express_tracking_number": null}]}}
```
Same bag already open → `resumed: true`.
Errors: `carton_not_found`, `carton_closed`, `missing_bag`, `bag_not_found`, `bag_already_open` (another bag is open: close it first), `bag_empty`.

### 7.3 `POST /skybox/api/carton/scan`
Body `{"carton": "CTN-00042", "code": "<skybill or tracking>"}`

Creates the Express shipment, **prints the Express label on the agent's printer**, adds the parcel to the carton.
```json
{"success": true, "carton": "CTN-00042", "count": 1,
 "scanned": {"parcel": "1Z999…", "order": "PO-0012",
             "express_tracking_number": "3023650…",
             "already_in_carton": false, "label_printed": true},
 "current_bag": {"bag": "PICKING-01", "expected": 3, "scanned": 1, "remaining": 2, "parcels": [ ... ]},
 "order_remaining": ["1Z888…"], "order_packed": false,
 "printer": {"...": "printer status"},
 "bags": [ ... ], "parcels": [ ... ]}
```
- `count` = parcels in the carton; `current_bag.scanned / remaining` = counters of the open bag.
- Scanning a parcel already in this carton reprints its label (`already_in_carton: true`), no double add.
- An order becomes **Packed** when all its parcels are scanned.

Errors: `carton_closed`, `no_bag_open`, `missing_code`, `parcel_not_in_bag`, `parcel_in_other_carton`, `order_not_picked`, `express_failed` (parcel not added, rescan to retry), `carton_refused` (+ message).

### 7.4 `POST /skybox/api/carton/bag/close`
Body `{"carton": "CTN-00042"}` (add `"force": true` to close with unscanned parcels)
```json
{"success": true, "carton": "CTN-00042", "count": 3,
 "closed_bag": {"bag": "PICKING-01", "state": "closed", "scanned": 3,
                "remaining": 0, "forced": false},
 "current_bag": null, "bags": [ ... ]}
```
Errors: `no_bag_open`, `bag_not_complete` (+ `remaining`: list of trackings).

### 7.5 `POST /skybox/api/carton/close`
Body `{"carton": "CTN-00042"}` (optional `"weight_kg": 12.4` to override)
```json
{"success": true, "carton": "CTN-00042", "state": "closed", "closed": true,
 "weight_kg": 12.4, "weight_auto": true, "count": 4,
 "bags": [{"bag": "PICKING-01", "scanned": 3}, {"bag": "PROCESSING-01", "scanned": 1}],
 "backoffice": {"state": "pending"}, "label_printed": true}
```
The open bag is closed automatically; the carton is sent to the backoffice.
The **carton label** is printed on the agent's printer (10×15: Shiplik, carton code + barcode, number of parcels, shipping address set in Settings > Carton label). `label_printed: false` → no printer configured for the agent.
Errors: `carton_closed`, `weight_required` (parcel weights unknown → send `weight_kg`).

### 7.6 Helpers
| endpoint | body | use |
|---|---|---|
| `/skybox/api/carton` | `{"carton": "CTN-00042"}` | full state (bags, current bag, parcels) – resume after an app restart |
| `/skybox/api/carton/remove` | `{"carton", "code"}` | remove a wrong scan |
| `/skybox/api/carton/reopen` | `{"carton"}` | reopen a closed carton (if the backoffice did not lock it) |

### 7.7 Handover to the transporter (role: packer)
**Flow:** choose the transporter → scan each carton (checked one by one) → confirm once.
All scanned cartons become **Shipped**; every order whose parcels are all in handed-over cartons becomes **Shipped** (Packed or Ready → Shipped, Shiplik receives DISPATCHED, parcels move to *Colis expédiés*).
A handed-over carton can no longer be reopened.

#### `POST /skybox/api/handover/couriers`
Body `{}` → the transporters of the *Transporteurs* menu.
```json
{"success": true, "count": 2,
 "couriers": [{"courier_id": 3, "name": "ARAS Global", "code": "ARAS"}]}
```

#### `POST /skybox/api/handover/check` — scan one carton (no write)
Body `{"carton": "CTN-00042"}`
```json
{"success": true, "carton_id": 42, "carton": "CTN-00042", "closed": true, "shipped": false,
 "count": 4, "weight_kg": 12.4, "courier": null, "shipped_at": null,
 "orders": [{"order_id": 12, "order": "PO-0012", "state": "packed", "client": "…"}],
 "parcels": [{"parcel": "1Z999…", "order": "PO-0012", "express_tracking_number": "3023650…"}]}
```
Add the carton to the list on screen only when `success` is `true`. Errors (with `message` to show):
`missing_carton_code`, `carton_not_found`, `carton_not_closed`, `carton_empty`, `carton_already_shipped` (+ `courier`, `shipped_at`), `order_not_packed`, `order_cancelled`, `cancel_requested`.

#### `POST /skybox/api/handover` — confirm
Body:
```json
{"courier_id": 3, "cartons": ["CTN-00042", "CTN-00043"]}
```
(or `"courier": "ARAS"`: code or name of the transporter.)
**All or nothing:** if one carton is refused, nothing changes:
```json
{"success": false, "error": "cartons_refused", "message": "Le carton CTN-00043 n'est pas ferme.",
 "refused": [{"carton": "CTN-00043", "error": "carton_not_closed", "message": "…"}]}
```
Success:
```json
{"success": true, "courier": {"courier_id": 3, "name": "ARAS Global", "code": "ARAS"},
 "agent": "Agent 1", "date": "2026-12-18 11:20:00", "delivery": "WH/OUT/00001",
 "count": 2, "parcels": 7,
 "cartons": [ ... same format as /handover/check ... ],
 "orders_shipped": [{"order_id": 12, "order": "PO-0012"}],
 "orders_waiting": [{"order_id": 13, "order": "PO-0013", "missing_cartons": ["CTN-00044"]}]}
```
`delivery`: the Odoo delivery (WH/OUT) created for this handover; it groups the cartons handed over together (Shiplik › Expédition › Livraisons).
`orders_waiting`: orders with parcels still in other cartons not handed over yet; they become Shipped when the last carton is handed over.
Errors: `missing_courier`, `courier_not_found`, `missing_cartons`, `cartons_refused`, `handover_refused` (+ `message`).

## 8. Track (any Skybox role)

### `POST /skybox/api/track`
Body (free text):
```json
{"q": "<skybill, tracking, suite, order or client>"}
```
or by field (combinable):
```json
{"skybill": "…", "tracking_number": "…", "suite_number": "…",
 "order": "…", "client": "…", "express_tracking_number": "…", "limit": 50}
```
Partial match, case ignored, 2 characters minimum, `limit` default 50 (max 200).
Errors: `missing_search`, `search_too_short`.
```json
{"success": true, "count": 1, "total": 1, "results": [{
  "phase": "order", "phase_label": "…", "progress": 60,
  "reference": "PO-0012", "tracking_numbers": "…", "client": "…",
  "skybill": "…", "status": "…", "location": "…",
  "parcels": [{"tracking_number": "…", "place": "PICKING-01",
               "pick_state": "PICKED", "express_tracking_number": "…"}]}]}
```

---

## 9. Whole process at a glance

```
RECEPTION (agent)        /bag_list → /bag/open → /receive × N → /bag/close
        │                 (one WH/IN reference per bag opening)
MATCH (Odoo office)      Match Prealertes (backoffice prealerte)
        │
SKYBOX PROCESSING        Skybox processes the bag (skybill, measures)
        │
STORE (agent)            scan bag: /putaway → per parcel: /store (no putaway bag)
        │
PREPARATION ORDER        Skybox sends the order → assignment loop → picker
        │
PICKING (picker)         /orders (every minute) → /order/scan × N → Picked
        │
PACKING (packer)         /carton/new → [ /carton/bag/open → /carton/scan × N
                         → /carton/bag/close ] × bags → /carton/close
        │
HANDOVER (packer)        /handover/couriers → /handover/check × cartons
                         → /handover  (cartons + orders → Shipped)
```
