<div align="center">

<img src="docs/readme/banner-skybox.svg" alt="Skybox pour Odoo 18 — de la réception à l'expédition" width="100%" />

<br />

<p>
  <img src="https://img.shields.io/badge/Odoo-18.0-714B67?style=for-the-badge&logo=odoo&logoColor=white" alt="Odoo 18" />
  <img src="https://img.shields.io/badge/Python-3.10+-2980B9?style=for-the-badge&logo=python&logoColor=white" alt="Python 3.10+" />
  <img src="https://img.shields.io/badge/PostgreSQL-DB-2980B9?style=for-the-badge&logo=postgresql&logoColor=white" alt="PostgreSQL" />
  <img src="https://img.shields.io/badge/OWL-stock_board-2980B9?style=for-the-badge" alt="OWL" />
  <img src="https://img.shields.io/badge/UI-FR_|_EN-DEB887?style=for-the-badge" alt="FR | EN" />
  <img src="https://img.shields.io/badge/License-LGPL--3-555?style=for-the-badge" alt="LGPL-3" />
</p>

<p>
  <b>L'intégration entrepôt entre Odoo 18 et Skybox, pilotée par une application mobile.</b><br />
  <sub>Réception · rapprochement · rangement · picking · colisage · expédition · étiquettes · suivi</sub>
</p>

<p>
  <a href="#-fonctionnalités">Fonctionnalités</a> &nbsp;·&nbsp;
  <a href="#-le-processus">Processus</a> &nbsp;·&nbsp;
  <a href="#️-tableau-de-stock">Stock</a> &nbsp;·&nbsp;
  <a href="#️-architecture">Architecture</a> &nbsp;·&nbsp;
  <a href="#-installation">Installation</a> &nbsp;·&nbsp;
  <a href="#️-configuration">Configuration</a> &nbsp;·&nbsp;
  <a href="#-api-mobile">API mobile</a> &nbsp;·&nbsp;
  <a href="#-crédits">Crédits</a>
</p>

</div>

<br />

## ✨ Fonctionnalités

<table>
<tr>
<td width="50%" valign="top"><p><b>📥 Réception</b><br /><sub>Les agents réceptionnent les colis dans des bags depuis l'app mobile. Chaque ouverture de bag reçoit une référence Odoo (<code>WH/IN/00012</code>), chaque colis un sous-numéro (<code>-1</code>, <code>-2</code>…).</sub></p><p><b>🔗 Rapprochement des prealertes</b><br /><sub>Les réceptions sont rapprochées des prealertes du backoffice (bouton ou cron horaire). Les réceptions sans correspondance peuvent devenir des prealertes locales.</sub></p><p><b>🛰️ Événements Skybox</b><br /><sub>Skybox pousse <code>PARCEL_PROCESSED</code>, <code>PARCEL_UPDATED</code>… vers Odoo : skybill, poids, dimensions, client, articles déclarés. Les événements refusés sont retraités automatiquement.</sub></p><p><b>🗄️ Rangement</b><br /><sub>On scanne un bag, puis on range chaque colis directement dans un emplacement. Les colis absents du bag scanné sont refusés, et Skybox est informé de chaque mouvement.</sub></p><p><b>🧺 Picking</b><br /><sub>Les ordres de préparation Skybox sont regroupés en batchs et distribués à tour de rôle aux pickers connectés, avec redistribution si un picker se déconnecte.</sub></p></td>
<td width="50%" valign="top"><p><b>📦 Colisage en cartons</b><br /><sub>Carton → bags → colis. Chaque scan crée l'envoi Express et imprime son étiquette. Le poids du carton est calculé automatiquement.</sub></p><p><b>🚚 Expédition</b><br /><sub>Les cartons et trackings sont poussés au backoffice. Les ordres passent en <i>Ready to ship</i>, puis <i>Shipped</i>, puis <i>Past orders</i>.</sub></p><p><b>🖨️ Agent d'impression</b><br /><sub>Un petit agent Python sur le PC de colisage imprime les étiquettes en silence (Windows, Linux, macOS), avec alerte si l'agent s'arrête.</sub></p><p><b>🗺️ Tableau de stock en direct</b><br /><sub>Vue plan ou colonnes de chaque emplacement, avec l'ancienneté des colis (récent, à surveiller, ancien) et des alertes.</sub></p><p><b>👥 Rôles cumulables &amp; 🌍 FR / EN</b><br /><sub>Packer, Picker, Agent, Manager et Admin sont des cases à cocher. Les écrans Odoo suivent la langue de chaque utilisateur ; l'API mobile répond toujours en français.</sub></p></td>
</tr>
</table>

<br />

## 🔄 Le processus

<img src="docs/readme/process.svg" alt="Le processus en 8 étapes : réception, rapprochement, traitement, rangement, ordre, picking, colisage, expédition" width="100%" />

| Étape | Qui | Comment | Résultat |
| --- | --- | --- | --- |
| **1. Réception** | Agent | `/bag/open` → `/receive` × N → `/bag/close` | Colis réceptionnés sous une référence `WH/IN` |
| **2. Rapprochement** | Bureau | *Match Prealertes* (ou cron horaire) | `Matched` / `Not found` |
| **3. Traitement** | Skybox | `POST /skybox/events` | Colis *Processed* (skybill, mesures) |
| **4. Rangement** | Agent | `/putaway` (scan du bag) → `/store` (colis + emplacement) | Colis *Stored*, mouvement STORED envoyé |
| **5. Ordre** | Skybox | Ordre de préparation → batch → picker suivant | Ordre *New* |
| **6. Picking** | Picker | `/orders` → `/order/scan` × N | Ordre *Picked* |
| **7. Colisage** | Packer | `/carton/new` → ouverture du bag → scan × N → fermeture du bag → `/carton/close` | Étiquettes Express imprimées, ordre *Ready to ship* |
| **8. Expédition** | Bureau | Transporteur + numéro de suivi | Ordre *Shipped* → *Past orders* |

> 🔎 À tout moment, `/track` retrouve un colis par skybill, numéro de suivi, suite, ordre ou client.

<br />

## 🗺️ Tableau de stock

<img src="docs/readme/stock-board.svg" alt="Tableau de stock en direct : colis par emplacement et par ancienneté" width="100%" />

**Skybox → Stock** affiche chaque emplacement marqué *Show in Stock*, avec deux modes : **Plan** (une tuile par emplacement, groupées par rangée) et **Colonnes** (un kanban par emplacement). Le bandeau du haut donne les totaux, la répartition par ancienneté (cliquable pour filtrer), le colis le plus ancien et une recherche. Les colis arrivés ou déplacés depuis la dernière actualisation sont mis en évidence.

| Seuil | Défaut | Réglage |
| --- | :---: | --- |
| 🟠 « À surveiller » | 7 jours | *Watch from (days)* |
| 🔴 « Ancien » | 30 jours | *Old from (days)* |
| 🔴 Badge d'alerte sur la zone | 25 jours | *Old parcels alert (days)* |

<sub>Les âges sont calculés avec l'horloge du serveur, pas celle du navigateur.</sub>

<br />

## 🏗️ Architecture

<img src="docs/readme/architecture.svg" alt="Architecture : application mobile, agent d'impression, Skybox, backoffice et API Express autour d'Odoo" width="100%" />

<details>
<summary><b>⏱️ Tâches planifiées</b></summary>

<br />

| Tâche | Fréquence |
| --- | --- |
| Redistribuer les ordres des pickers déconnectés | toutes les minutes |
| Déconnecter les jetons mobiles expirés | toutes les minutes |
| Vérifier si l'agent d'impression est arrêté | toutes les 2 minutes |
| Pousser les trackings Express et les cartons au backoffice | toutes les 5 minutes |
| Retraiter les événements refusés (bag ouvert, colis inconnu) | toutes les 10 minutes |
| Rapprocher les réceptions et créer les prealertes | toutes les heures |

</details>

<br />

## 🚀 Installation

> Prérequis : **Odoo 18** (Community ou Enterprise) avec les modules `stock`, `hr` et `mail`.

```bash
# 1. Placer le module dans votre addons path
cd /chemin/vers/odoo/addons
git clone git@github.com:YassirEdk/sky-box.git skybox_custom
```

```bash
# 2. L'installer
odoo -d <base> -i skybox_custom
```

```bash
# 3. Le mettre à jour après un pull
odoo -d <base> -u skybox_custom
```

> [!NOTE]
> Le dossier doit s'appeler **`skybox_custom`** : c'est le nom technique utilisé dans les assets du manifeste.

Pour les écrans en français : **Paramètres → Langues → ajouter Français**, puis mettre la langue de l'utilisateur sur Français.

<details>
<summary><b>🛠️ Scripts de mise en place (<code>Setup/</code>)</b></summary>

<br />

`Setup/setup_inventory.sh` durcit la configuration Odoo, ouvre l'accès au réseau local (ufw) et lance `setup_inventory.py` dans `odoo shell`. Ce dernier active les emplacements et routes multi-étapes, puis crée l'entrepôt (réception en 2 étapes, livraison pick + ship par défaut). Il est idempotent. Adapter les paramètres en tête des deux fichiers avant de les lancer.

</details>

<br />

## ⚙️ Configuration

<details>
<summary><b>👥 Utilisateurs et rôles</b></summary>

<br />

**Paramètres → Utilisateurs → section *Skybox*.** Cocher un ou plusieurs rôles :

| Rôle | Ce qu'il ouvre dans l'app mobile |
| --- | --- |
| **Agent** | Réception, rangement, transfert |
| **Picker** | Picking (et entre dans la boucle de distribution des ordres) |
| **Packer** | Colisage (cartons) |
| **Manager** | Tout |
| **Admin** | Tout (inclut tous les autres rôles) |

</details>

<details>
<summary><b>🔑 Clés API</b></summary>

<br />

**Skybox → Configuration → Gestion des API**

| Type | Utilisée par | Rôle |
| --- | --- | --- |
| **Login** | App mobile | Authentifie les utilisateurs Odoo sur `/skybox/api/login` |
| **My API** | Skybox | Envoie les événements sur `POST /skybox/events` (test : `GET /skybox/ping`) |
| **External API** | Odoo | Appelle le backoffice (rapprochement des prealertes, cartons) |

</details>

<details>
<summary><b>📍 Bags, emplacements et réglages</b></summary>

<br />

- Les **bags** sont créés dans Odoo (`BAG001`, `PROCESSING-01`, `PICKING-01`…) ; tous les types de bag sont acceptés partout.
- **Emplacements** : donner un code-barres à chaque emplacement et cocher *Show in Stock* pour le voir sur le tableau de stock.
- **Paramètres → Skybox** : code entrepôt, URL et clé de l'API Express, adresse de l'expéditeur, taille des batchs (10 colis par défaut), délai de réaffectation des pickers (60 min par défaut), seuils d'ancienneté.

</details>

<details>
<summary><b>🖨️ Agent d'impression</b></summary>

<br />

Sur le PC relié à l'imprimante d'étiquettes (Python 3.8+, aucune dépendance) :

```bash
# Lister les imprimantes du PC
python agent/skybox_print_agent.py --list-printers
```

```bash
# Tester sans imprimer (enregistre les PDF dans un dossier)
python agent/skybox_print_agent.py --url https://<hote-odoo> --token <jeton imprimante> --dry-run
```

```bash
# Lancer l'agent
python agent/skybox_print_agent.py --url https://<hote-odoo> --token <jeton imprimante> --printer "ZDesigner ZD420"
```

```bash
# Windows : installer comme service (démarrage auto, redémarrage, PC maintenu éveillé)
python agent/skybox_print_agent.py --url https://<hote-odoo> --token <jeton imprimante> --printer "ZDesigner ZD420" --install
```

Le jeton se trouve sur la fiche de l'imprimante : **Skybox → Configuration → Imprimantes**. Sous Windows, [SumatraPDF](https://www.sumatrapdfreader.org) doit être installé.

</details>

<br />

## 📱 API mobile

Tous les endpoints sont des appels **JSON-RPC `POST`** avec un jeton Bearer :

```http
POST https://<hote-odoo>/skybox/api/<endpoint>
Authorization: Bearer <access_token>
Content-Type: application/json

{"jsonrpc": "2.0", "params": { ... }}
```

| Domaine | Endpoints | Rôle |
| --- | --- | --- |
| 🔐 Session | `login` · `me` · `logout` | – |
| 📥 Réception | `bag_list` · `bag/open` · `receive` · `bag/close` | Agent |
| 🗄️ Rangement | `putaway` · `store` · `bags` | Agent |
| ↔️ Transfert | `transfer/check` · `transfer` | Agent |
| 🧺 Picking | `orders` · `order` · `order/scan` · `order/step` | Picker |
| 📦 Colisage | `carton/new` · `carton/bag/open` · `carton/scan` · `carton/bag/close` · `carton/close` | Packer |
| 🔎 Suivi | `track` | Tous les rôles |

📖 **Référence complète (corps, réponses, codes d'erreur) :** [`doc/Skybox_Mobile_API.md`](doc/Skybox_Mobile_API.md) · [PDF](doc/Skybox_Mobile_API.pdf)

> [!IMPORTANT]
> L'API répond toujours en français. Les applications doivent comparer les **codes** (`error`, `state`), jamais les textes.

<details>
<summary><b>Autres endpoints (Skybox et agent d'impression)</b></summary>

<br />

| Endpoint | Appelant | Rôle |
| --- | --- | --- |
| `POST /skybox/events` | Skybox | Événements colis et ordres |
| `GET /skybox/ping` | Skybox | Test de connexion |
| `/skybox/print/jobs` | Agent d'impression | Récupérer les étiquettes à imprimer, puis confirmer |

</details>

<br />

## 🗂️ Structure du projet

<details>
<summary><b>📁 Arborescence</b></summary>

<br />

```
skybox_custom/
├── __manifest__.py
├── agent/            # agent d'impression du PC de colisage
├── controllers/      # API mobile, événements Skybox, routes de l'agent d'impression
├── models/           # réceptions, colis, ordres, cartons, Express, rôles…
├── views/            # écrans et menus Odoo
├── data/             # séquences, crons, données initiales
├── security/         # rôles (groupes) et droits d'accès
├── i18n/             # traduction française (fr.po) et modèle (.pot)
├── migrations/       # scripts de mise à jour
├── static/           # tableau de stock (OWL), styles
├── doc/              # référence de l'API mobile
├── Setup/            # scripts de mise en place de l'inventaire
└── docs/readme/      # visuels de ce README
```

</details>

### 🌍 Traductions

- Les textes source sont en **anglais** ; le français est dans [`i18n/fr.po`](i18n/fr.po).
- Les écrans Odoo suivent la langue de chaque utilisateur (Français → français, toute autre langue → anglais).
- Après avoir modifié des textes dans le code, régénérer le modèle depuis Odoo (*Paramètres → Traductions → Exporter*) et mettre à jour `fr.po`.

<br />

## 🛣️ Feuille de route

- [x] Références de réception par ouverture de bag
- [x] Rangement sans bag de rangement
- [x] Colisage carton → bags → colis
- [x] Utilisateurs multi-rôles
- [x] Interface français / anglais
- [ ] Impression des étiquettes de carton
- [ ] Annulation de réception envoyée au backoffice

<br />

## 👤 Crédits

<div align="center">

Conçu &amp; développé par<br />
<a href="https://eddakhouche-prtfl.vercel.app/"><img src="https://img.shields.io/badge/%3C%20EDDAKHOUCHE%20%2F%3E-0b1a2b?style=for-the-badge&labelColor=0b1a2b&color=2980B9" alt="Eddakhouche" /></a>

<br /><br />

<sub>Skybox pour Odoo 18 · LGPL-3</sub>

</div>
