<div align="center">

# 📦 Skybox for Odoo

**Warehouse integration between Odoo 18 and Skybox: reception, storage, picking, packing and shipping, driven by a mobile app.**

![Odoo](https://img.shields.io/badge/Odoo-18.0-714B67?style=for-the-badge&logo=odoo&logoColor=white)
![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=for-the-badge&logo=python&logoColor=white)
![License](https://img.shields.io/badge/License-LGPL--3-blue?style=for-the-badge)
![Languages](https://img.shields.io/badge/UI-FR%20%7C%20EN-success?style=for-the-badge)

[Features](#-features) •
[Process](#-the-process-from-a-to-z) •
[Installation](#-installation) •
[Configuration](#%EF%B8%8F-configuration) •
[Mobile API](#-mobile-api) •
[Project structure](#-project-structure)

</div>

---

## ✨ Features

| | Feature | What it does |
|---|---|---|
| 📥 | **Reception** | Agents receive parcels into bags from the mobile app. Each bag opening gets one Odoo reference (`WH/IN/00012`), and each parcel a sub-number (`-1`, `-2`…). |
| 🔗 | **Pre-alert matching** | Receptions are matched with backoffice pre-alerts (button or hourly cron). Unmatched ones can be turned into local pre-alerts. |
| 🛰️ | **Skybox events** | Skybox pushes `PARCEL_PROCESSED`, `PARCEL_UPDATED`… to Odoo: skybill, weights, dimensions, customer, declared items. |
| 🗄️ | **Put away** | Scan a bag, then store each parcel straight into a bin. Skybox is told about every movement. |
| 🧺 | **Picking** | Preparation orders from Skybox are grouped into batches and given in turn to connected pickers. |
| 📦 | **Carton packing** | Carton → bags → parcels. Each scan creates the Express shipment and prints its label. The carton weight is calculated automatically. |
| 🚚 | **Shipping** | Cartons are pushed to the backoffice. Orders move to *Ready to ship*, then *Shipped*, then *Past orders*. |
| 🖨️ | **Print agent** | A small Python agent on the packing PC prints labels silently (Windows, Linux, macOS). |
| 🗺️ | **Live stock board** | Map / columns view of every location, with parcel age (recent, to watch, old) and alerts. |
| 👥 | **Multi-role users** | Packer, Picker, Agent, Manager and Admin are checkboxes, so one user can hold several roles. |
| 🌍 | **French / English** | The Odoo screens follow each user's language. The mobile API always answers in French. |

---

## 🔄 The process from A to Z

```mermaid
flowchart LR
    A[📥 Reception<br/><sub>agent · mobile</sub>] --> B[🔗 Matching<br/><sub>Odoo office</sub>]
    B --> C[🛰️ Skybox processing<br/><sub>events → Odoo</sub>]
    C --> D[🗄️ Put away<br/><sub>agent · mobile</sub>]
    D --> E[📋 Preparation order<br/><sub>Skybox → Odoo</sub>]
    E --> F[🧺 Picking<br/><sub>picker · mobile</sub>]
    F --> G[📦 Packing<br/><sub>packer · mobile</sub>]
    G --> H[🚚 Shipping<br/><sub>Odoo office</sub>]
```

| Step | Who | How | Result |
|---|---|---|---|
| **1. Reception** | Agent | `/bag/open` → `/receive` × N → `/bag/close` | Parcels received under one `WH/IN` reference |
| **2. Matching** | Office | *Match Prealertes* (or hourly cron) | `Matched` / `Not found` |
| **3. Processing** | Skybox | `POST /skybox/events` | Parcel *Processed* (skybill, measures) |
| **4. Put away** | Agent | `/putaway` (scan bag) → `/store` (parcel + bin) | Parcel *Stored*, STORED movement sent |
| **5. Order** | Skybox | Preparation order → batch → next picker | Order *New* |
| **6. Picking** | Picker | `/orders` → `/order/scan` × N | Order *Picked* |
| **7. Packing** | Packer | `/carton/new` → bag open → scan × N → bag close → `/carton/close` | Express labels printed, order *Ready to ship* |
| **8. Shipping** | Office | Carrier + tracking number | Order *Shipped* → *Past orders* |

> 🔎 At any time, `/track` finds a parcel by skybill, tracking number, suite, order or customer.

---

## 🚀 Installation

### Requirements
- **Odoo 18** (Community or Enterprise)
- Odoo modules: `stock`, `hr`, `mail`

### Steps

```bash
# 1. Put the module in your addons path
cd /path/to/odoo/addons
git clone git@github.com:YassirEdk/sky-box.git skybox_custom

# 2. Install it
odoo -d <database> -i skybox_custom

# 3. Upgrade after a pull
odoo -d <database> -u skybox_custom
```

> 🇫🇷 To get French screens: **Settings → Languages → add Français**, then set the user's language to Français.

---

## ⚙️ Configuration

<details>
<summary><b>👥 Users and roles</b></summary>

<br>

**Settings → Users → *Skybox* section.** Tick one or more roles:

| Role | Opens in the mobile app |
|---|---|
| **Agent** | Reception, Put away, Transfer |
| **Picker** | Picking (and joins the order assignment loop) |
| **Packer** | Packing (cartons) |
| **Manager** | Everything |
| **Admin** | Everything (includes all the other roles) |

</details>

<details>
<summary><b>🔑 API keys</b></summary>

<br>

**Skybox → Configuration → API management**

| Type | Used by | Purpose |
|---|---|---|
| **Login** | Mobile app | Authenticates Odoo users on `/skybox/api/login` |
| **My API** | Skybox | Sends events to `POST /skybox/events` (test with `GET /skybox/ping`) |
| **External API** | Odoo | Calls the backoffice (pre-alert matching, cartons) |

</details>

<details>
<summary><b>📍 Bags, locations and settings</b></summary>

<br>

- **Bags** are created in Odoo (`BAG001`, `PROCESSING-01`, `PICKING-01`…), and every bag type is accepted everywhere.
- **Locations**: give each bin a barcode and tick *Show in Stock* to see it on the stock board.
- **Settings → Skybox**: warehouse code, Express API URL and key, sender address, batch size, picker reassignment delay, parcel age thresholds.

</details>

<details>
<summary><b>🖨️ Print agent</b></summary>

<br>

On the PC connected to the label printer (Python 3.8+, no dependencies):

```bash
# List the printers on this PC
python agent/skybox_print_agent.py --list-printers

# Test without printing (saves the PDFs in a folder)
python agent/skybox_print_agent.py --url https://<odoo-host> --token <printer token> --dry-run

# Run it
python agent/skybox_print_agent.py --url https://<odoo-host> --token <printer token> --printer "ZDesigner ZD420"

# Windows: install as a service (auto start, restart, keeps the PC awake)
python agent/skybox_print_agent.py --url https://<odoo-host> --token <printer token> --printer "ZDesigner ZD420" --install
```

The printer token is on the printer form: **Skybox → Configuration → Printers**. On Windows, [SumatraPDF](https://www.sumatrapdfreader.org) must be installed.

</details>

---

## 📱 Mobile API

All endpoints are **JSON-RPC `POST`** calls with a Bearer token:

```http
POST https://<odoo-host>/skybox/api/<endpoint>
Authorization: Bearer <access_token>
Content-Type: application/json

{"jsonrpc": "2.0", "params": { ... }}
```

| Area | Endpoints | Role |
|---|---|---|
| 🔐 Session | `login` · `me` · `logout` | – |
| 📥 Reception | `bag_list` · `bag/open` · `receive` · `bag/close` | Agent |
| 🗄️ Put away | `putaway` · `store` · `bags` | Agent |
| ↔️ Transfer | `transfer/check` · `transfer` | Agent |
| 🧺 Picking | `orders` · `order` · `order/scan` · `order/step` | Picker |
| 📦 Packing | `carton/new` · `carton/bag/open` · `carton/scan` · `carton/bag/close` · `carton/close` | Packer |
| 🔎 Track | `track` | Any role |

📖 **Full reference with every body, answer and error code:** [`doc/Skybox_Mobile_API.md`](doc/Skybox_Mobile_API.md)

<details>
<summary><b>Other endpoints (Skybox and print agent)</b></summary>

<br>

| Endpoint | Caller | Purpose |
|---|---|---|
| `POST /skybox/events` | Skybox | Parcel and order events |
| `GET /skybox/ping` | Skybox | Connectivity test |
| `/skybox/print/jobs` | Print agent | Get labels to print, then confirm |

</details>

---

## 🗂️ Project structure

```
skybox_custom/
├── 📄 __manifest__.py
├── 🖨️ agent/            Print agent for the packing PC
├── 🌐 controllers/      Mobile API, Skybox events, print agent routes
├── 🧩 models/           Receptions, parcels, orders, cartons, Express, roles…
├── 🖼️ views/            Odoo screens and menus
├── 🗃️ data/             Sequences, crons, initial data
├── 🔐 security/         Roles (groups) and access rights
├── 🌍 i18n/             French translation (fr.po) and template (.pot)
├── 🔁 migrations/       Upgrade scripts
├── 🎨 static/           Stock board (OWL), styles
├── 📚 doc/              Mobile API reference
└── 🛠️ Setup/            Inventory setup scripts
```

---

## 🌍 Translations

- Source texts are in **English**; the French is in [`i18n/fr.po`](i18n/fr.po).
- The Odoo screens follow each user's language (Français → French, anything else → English).
- The **mobile API always answers in French**. Apps should compare the codes (`error`, `state`), never the texts.

After changing texts in the code, regenerate the template from Odoo (*Settings → Translations → Export*) and update `fr.po`.

---

## 🛣️ Roadmap

- [x] Reception references per bag opening
- [x] Put away without a putaway bag
- [x] Carton → bags → parcels packing flow
- [x] Multi-role users
- [x] French / English interface
- [ ] Carton label printing
- [ ] Reception cancellation sent to the backoffice

---

<div align="center">

Made with ❤️ by **Yassir** · Odoo 18 · LGPL-3

</div>
