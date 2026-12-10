/** @odoo-module **/
/**
 * Menu Skybox > Stock : tableau d'entrepot en direct.
 *
 * Deux modes d'affichage :
 *  - "Plan" : une tuile par emplacement, regroupees par rangee (emplacement
 *    parent, ou lettre du code quand tout est au meme niveau). Tient sur un
 *    ecran meme avec des dizaines d'emplacements ; un clic ouvre le detail
 *    de la zone (ses colis) dans un panneau lateral.
 *  - "Colonnes" : une colonne de kanban par emplacement, colis empiles
 *    (pratique avec peu de zones).
 *
 * Au-dessus, un bandeau de pilotage : totaux, repartition par anciennete
 * (cliquable pour filtrer), colis le plus ancien, recherche de colis, et
 * actualisation automatique toutes les REFRESH_SECONDS secondes. Les colis
 * arrives ou deplaces depuis l'actualisation precedente sont mis en
 * evidence pendant MARK_SECONDS.
 */
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { kanbanView } from "@web/views/kanban/kanban_view";
import { KanbanRenderer } from "@web/views/kanban/kanban_renderer";
import {
    Component,
    onMounted,
    onWillUnmount,
    onWillUpdateProps,
    status,
    useState,
    useSubEnv,
} from "@odoo/owl";
import {
    SkyboxZoneColumn,
    ageLimits,
    createStockBoard,
    formatShortAge,
    itemIsVisible,
    serverNow,
    stockAgeLevel,
    summarizeZone,
    zoneCode,
} from "@skybox_custom/js/stock_items_field";

const { DateTime } = luxon;

const REFRESH_SECONDS = 30;
const MARK_SECONDS = 12;
// Une actualisation remplacee par une recherche ne se termine jamais
// (keepLast du modele) : on la considere abandonnee apres ce delai.
const STALE_REFRESH_MS = 20000;
// Au-dela de ce nombre d'emplacements, le Plan est le mode par defaut.
const MAP_DEFAULT_ABOVE = 8;
const MODE_STORAGE_KEY = "skybox.stock.mode";

const ITEMS_FIELD = "skybox_stock_items";

/** Tuiles d'anciennete du bandeau ; libelles d'apres les seuils des Parametres. */
function ageTiles(board) {
    const { warnDays, oldDays } = ageLimits(board);
    return [
        { level: "fresh", label: _t("Recent"), hint: `< ${warnDays} ${_t("d")}`, icon: "fa-leaf" },
        { level: "warn", label: _t("To watch"), hint: `${warnDays} - ${oldDays} ${_t("d")}`, icon: "fa-clock-o" },
        { level: "old", label: _t("Old"), hint: `> ${oldDays} ${_t("d")}`, icon: "fa-exclamation-triangle" },
    ];
}

const naturalCompare = (a, b) =>
    (a || "").localeCompare(b || "", undefined, { numeric: true, sensitivity: "base" });

function readSavedMode() {
    try {
        const mode = window.localStorage.getItem(MODE_STORAGE_KEY);
        return mode === "map" || mode === "lanes" ? mode : null;
    } catch {
        return null;
    }
}

function saveMode(mode) {
    try {
        window.localStorage.setItem(MODE_STORAGE_KEY, mode);
    } catch {
        // Stockage indisponible (navigation privee...) : choix non memorise.
    }
}

/** Colis affiches -> emplacement : Map(id du colis -> id de l'emplacement). */
function parcelLocations(list) {
    const map = new Map();
    if (!list || list.isGrouped) {
        return map;
    }
    for (const record of list.records) {
        for (const item of record.data[ITEMS_FIELD] || []) {
            map.set(item.id, record.resId);
        }
    }
    return map;
}

/**
 * Seuils (jours) des Parametres Skybox > Stock, portes par chaque emplacement :
 * { alertDays, warnDays, oldDays } (seulement les valeurs disponibles).
 */
function daySettingsOf(list) {
    const record = list && !list.isGrouped ? list.records[0] : null;
    const settings = {};
    if (record) {
        for (const [key, field] of [
            ["alertDays", "skybox_alert_days"],
            ["warnDays", "skybox_warn_days"],
            ["oldDays", "skybox_old_days"],
        ]) {
            if (Number.isInteger(record.data[field])) {
                settings[key] = record.data[field];
            }
        }
    }
    return settings;
}

/** Emplacements du record list, filtrables par "zones vides masquees". */
function zoneRecords(list, board) {
    const records = list.records;
    return board.hideEmpty
        ? records.filter((record) => (record.data[ITEMS_FIELD] || []).length)
        : records;
}

/**
 * Rangees du plan. Emplacements a plusieurs niveaux (WH/Stock/Zone A/A01,
 * WH/Stock/Zone A/A02...) : une rangee par emplacement parent. Tous au meme
 * niveau (WH/Stock/Zone A1, Zone A2, Zone B1...) : une rangee par lettre du
 * code (A, B...).
 */
function groupZones(zones) {
    const parentOf = (zone) => zone.path.split("/").slice(0, -1).join("/");
    const parents = [...new Set(zones.map(parentOf))];
    let keyOf;
    let labelOf;
    if (parents.length > 1) {
        // Prefixe commun (WH/Stock) retire des libelles.
        const split = parents.map((p) => p.split("/"));
        let common = 0;
        while (split.every((parts) => parts.length > common && parts[common] === split[0][common])) {
            common++;
        }
        keyOf = parentOf;
        labelOf = (key) => key.split("/").slice(common).join(" / ") || key.split("/").pop();
    } else {
        const word = zones.every((zone) => /^zone\b/i.test(zone.name)) ? _t("Zone") : _t("Row");
        keyOf = (zone) => (zone.code.match(/^[A-Z]+/) || [""])[0];
        labelOf = (key) => (key ? `${word} ${key}` : _t("Others"));
    }
    const byKey = new Map();
    for (const zone of zones) {
        const key = keyOf(zone);
        if (!byKey.has(key)) {
            byKey.set(key, []);
        }
        byKey.get(key).push(zone);
    }
    // Regroupement inutile (une seule rangee, ou une rangee par zone).
    if (byKey.size === 1 || byKey.size === zones.length) {
        const label = (parents[0] || "").split("/").pop() || _t("Locations");
        return [{ key: "all", label, zones: [...zones].sort((a, b) => naturalCompare(a.name, b.name)) }];
    }
    return [...byKey.entries()]
        .sort(([a], [b]) => naturalCompare(a, b))
        .map(([key, list]) => ({
            key: key || "_",
            label: labelOf(key),
            zones: list.sort((a, b) => naturalCompare(a.name, b.name)),
        }));
}

export class SkyboxStockMap extends Component {
    static template = "skybox.StockMap";
    static components = { SkyboxZoneColumn };
    static props = { list: Object };
    // Boites dessinees par tuile (au plus) ; le nombre de colis reste exact.
    boxLimit = 9;

    setup() {
        this.board = useState(this.env.skyboxBoard);
    }

    /** Rangees, tuiles et zone ouverte, calcules une fois par rendu. */
    get mapInfo() {
        const board = this.board;
        const zones = zoneRecords(this.props.list, board).map((record) => {
            const items = record.data[ITEMS_FIELD] || [];
            const name = record.data.name || "";
            return {
                id: record.resId,
                name,
                path: record.data.complete_name || name,
                code: zoneCode(name),
                // Badge jaune : nom complet de l'emplacement ("ZONE B1").
                label: name.trim().toUpperCase() || zoneCode(name),
                items,
                ...summarizeZone(items, board),
            };
        });
        const groups = groupZones(zones);
        for (const group of groups) {
            group.total = group.zones.reduce((sum, zone) => sum + zone.items.length, 0);
            group.occupied = group.zones.filter((zone) => zone.items.length).length;
        }
        return {
            groups,
            count: zones.length,
            filtering: zones.length ? zones[0].filtering : false,
            selected: zones.find((zone) => zone.id === board.selected) || null,
        };
    }

    slotTitle(zone) {
        const lines = [zone.name, _t("%s parcels", zone.items.length)];
        if (zone.oldestAge) {
            lines.push(_t("Oldest: %s", zone.oldestAge));
        }
        return lines.join("\n");
    }

    alertTitle(zone) {
        return _t("%(count)s parcels in stock for %(days)s days or more", {
            count: zone.alertCount,
            days: this.board.alertDays,
        });
    }

    select(zoneId) {
        this.board.selected = this.board.selected === zoneId ? null : zoneId;
    }

    close() {
        this.board.selected = null;
    }
}

export class SkyboxStockDashboard extends Component {
    static template = "skybox.StockDashboard";
    static props = { list: Object, onRefresh: Function };

    setup() {
        this.board = useState(this.env.skyboxBoard);
    }

    get ageTiles() {
        return ageTiles(this.board);
    }

    /** Totaux du tableau, calcules une fois par rendu. */
    get stats() {
        const now = this.board.now;
        const filtering = this.isFiltering;
        const stats = {
            total: 0,
            fresh: 0,
            warn: 0,
            old: 0,
            zones: 0,
            occupied: 0,
            matches: 0,
            oldest: null,
        };
        for (const record of this.props.list.records) {
            const items = record.data[ITEMS_FIELD] || [];
            stats.zones++;
            if (items.length) {
                stats.occupied++;
            }
            for (const item of items) {
                stats.total++;
                stats[stockAgeLevel(item.received_at, now, this.board)]++;
                if (filtering && itemIsVisible(item, this.board)) {
                    stats.matches++;
                }
                if (
                    item.received_at &&
                    (!stats.oldest || item.received_at < stats.oldest.item.received_at)
                ) {
                    stats.oldest = { item, zone: record.data.name, zoneId: record.resId };
                }
            }
        }
        stats.occupancy = stats.zones ? Math.round((100 * stats.occupied) / stats.zones) : 0;
        stats.oldestAge = stats.oldest ? formatShortAge(stats.oldest.item.received_at, now) : "";
        return stats;
    }

    get isFiltering() {
        return Boolean(this.board.age || (this.board.query || "").trim());
    }

    setMode(mode) {
        this.board.mode = mode;
        saveMode(mode);
    }

    resultsLabel(count) {
        return count > 1 ? _t("results") : _t("result");
    }

    hideEmptyTitle() {
        return this.board.hideEmpty ? _t("Show empty zones") : _t("Hide empty zones");
    }

    ageTileTitle(tile) {
        return this.board.age === tile.level
            ? _t("Remove the filter")
            : _t("Show only: %s", tile.label);
    }

    oldestTitle(tracking) {
        return this.isFocused(tracking) ? _t("Remove the filter") : _t("Find this parcel on the board");
    }

    toggleHideEmpty() {
        this.board.hideEmpty = !this.board.hideEmpty;
    }

    toggleAge(level) {
        this.board.age = this.board.age === level ? null : level;
    }

    /** Le colis est-il deja recherche (tuile "Plus ancien" active) ? */
    isFocused(tracking) {
        return Boolean(tracking) && this.board.query === tracking;
    }

    /**
     * Retrouve un colis : recherche sur son suivi et ouvre sa zone.
     * Second clic sur le meme colis : retire le filtre et ferme la zone.
     */
    focusParcel(tracking, zoneId) {
        if (this.isFocused(tracking)) {
            this.board.query = "";
            this.board.selected = null;
            return;
        }
        this.board.age = null;
        this.board.query = tracking || "";
        this.board.selected = zoneId || null;
    }

    onSearchInput(ev) {
        this.board.query = ev.target.value;
        if (!this.board.query.trim()) {
            return;
        }
        // Une seule zone contient des resultats : on l'ouvre.
        const zoneIds = this.props.list.records
            .filter((record) =>
                (record.data[ITEMS_FIELD] || []).some((item) => itemIsVisible(item, this.board))
            )
            .map((record) => record.resId);
        if (zoneIds.length === 1) {
            this.board.selected = zoneIds[0];
        }
    }

    clearFilters() {
        this.board.query = "";
        this.board.age = null;
    }
}

export class SkyboxStockKanbanRenderer extends KanbanRenderer {
    static template = "skybox.StockKanbanRenderer";
    static components = { ...KanbanRenderer.components, SkyboxStockDashboard, SkyboxStockMap };

    setup() {
        super.setup();
        this.board = createStockBoard();
        Object.assign(this.board, {
            mode:
                readSavedMode() ||
                (this.props.list.records.length > MAP_DEFAULT_ABOVE ? "map" : "lanes"),
            hideEmpty: false,
            selected: null, // emplacement ouvert dans le Plan
            auto: true,
            refreshing: false,
            error: false,
            lastRefresh: Date.now(),
            lastMove: null,
            alertDays: undefined,
            warnDays: undefined,
            oldDays: undefined,
            ...daySettingsOf(this.props.list),
        });
        // Lecture dans le template (mode, zones vides) : rendu quand ils changent.
        this.boardState = useState(this.board);
        useSubEnv({ skyboxBoard: this.board });
        onWillUpdateProps((nextProps) => {
            // Nouvelle liste (recherche, pagination ou notre actualisation) :
            // une actualisation encore en cours est perimee.
            if (nextProps.list !== this.props.list) {
                // Parametres relus a chaque chargement (actualisation comprise).
                Object.assign(this.board, daySettingsOf(nextProps.list));
                this.refreshToken = (this.refreshToken || 0) + 1;
                this.board.refreshing = false;
                this.board.lastRefresh = Date.now();
            }
        });
        onMounted(() => {
            this.clock = setInterval(() => this.tick(), 1000);
        });
        onWillUnmount(() => clearInterval(this.clock));
    }

    get showBoard() {
        return !this.props.list.isGrouped && this.props.list.records.length > 0;
    }

    get mapMode() {
        return this.showBoard && this.boardState.mode === "map";
    }

    /** Plan : pas de cartes kanban. Colonnes : zones vides masquees si demande. */
    getGroupsOrRecords() {
        if (this.mapMode) {
            return [];
        }
        if (this.showBoard && this.boardState.hideEmpty) {
            return zoneRecords(this.props.list, this.boardState).map((record) => ({
                record,
                key: record.id,
            }));
        }
        return super.getGroupsOrRecords();
    }

    tick() {
        const board = this.board;
        const nowMs = Date.now();
        board.now = serverNow();
        for (const [id, mark] of Object.entries(board.marks)) {
            if (mark.until <= nowMs) {
                delete board.marks[id];
            }
        }
        if (board.auto && !document.hidden && nowMs - board.lastRefresh >= REFRESH_SECONDS * 1000) {
            this.refresh();
        }
    }

    /** Recharge les emplacements et repere les colis arrives / deplaces / sortis. */
    async refresh() {
        const board = this.board;
        if (board.refreshing && Date.now() - this.refreshStartedAt < STALE_REFRESH_MS) {
            return;
        }
        const token = (this.refreshToken = (this.refreshToken || 0) + 1);
        this.refreshStartedAt = Date.now();
        board.refreshing = true;
        const model = this.props.list.model;
        const before = parcelLocations(this.props.list);
        try {
            await model.load();
            if (token !== this.refreshToken || status(this) === "destroyed") {
                return;
            }
            model.notify();
            this.trackMoves(before, parcelLocations(model.root));
            board.error = false;
        } catch {
            // Serveur injoignable : on reessaiera au prochain cycle.
            board.error = true;
        } finally {
            if (token === this.refreshToken) {
                board.refreshing = false;
                board.lastRefresh = Date.now();
            }
        }
    }

    trackMoves(before, after) {
        if (!before.size && !after.size) {
            return;
        }
        const until = Date.now() + MARK_SECONDS * 1000;
        const move = { entered: 0, moved: 0, left: 0, at: Date.now() };
        for (const [id, locationId] of after) {
            if (!before.has(id)) {
                move.entered++;
                this.board.marks[id] = { kind: "new", until };
            } else if (before.get(id) !== locationId) {
                move.moved++;
                this.board.marks[id] = { kind: "moved", until };
            }
        }
        for (const id of before.keys()) {
            if (!after.has(id)) {
                move.left++;
            }
        }
        if (move.entered || move.moved || move.left) {
            this.board.lastMove = move;
        }
    }
}

export const skyboxStockKanbanView = {
    ...kanbanView,
    Renderer: SkyboxStockKanbanRenderer,
};

registry.category("views").add("skybox_stock_kanban", skyboxStockKanbanView);
