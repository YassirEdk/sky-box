/** @odoo-module **/
/**
 * Menu Skybox > Stock : une zone (emplacement) du tableau d'entrepot.
 *
 * En-tete simple (nom de la zone, nombre de colis), puis les colis empiles
 * du plus ancien au plus recent,
 * avec le temps passe en stock (depuis la reception) mis a jour chaque
 * seconde.
 *
 * L'horloge, la recherche, le filtre d'anciennete et les colis a mettre en
 * evidence (arrives / deplaces) viennent du tableau (env.skyboxBoard, voir
 * stock_warehouse_board.js). Hors de ce tableau, le widget a sa propre
 * horloge.
 */
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { session } from "@web/session";
import { standardFieldProps } from "@web/views/fields/standard_field_props";
import { Component, onMounted, onWillUnmount, reactive, useState } from "@odoo/owl";

const { DateTime } = luxon;

// Ecart entre l'horloge du serveur et celle du PC (ms), mesure au chargement
// de la page. Un PC a l'heure fausse (ex. fuseau mal regle) afficherait sinon
// "0 secondes" (reception "dans le futur") ou une anciennete fausse.
const CLOCK_OFFSET_MS = Number.isFinite(session.skybox_server_now)
    ? session.skybox_server_now - Date.now()
    : 0;

/** Maintenant (UTC), a l'heure du serveur. */
export function serverNow() {
    return DateTime.utc().plus({ milliseconds: CLOCK_OFFSET_MS });
}

const UNITS = [
    ["years", "year", "years"],
    ["months", "month", "months"],
    ["days", "day", "days"],
    ["hours", "hour", "hours"],
    ["minutes", "minute", "minutes"],
    ["seconds", "second", "seconds"],
];

// Unites courtes (bandeau, en-tetes de zone) : "14d 21h" / "14j 21h".
function shortUnit(key) {
    return {
        years: _t("y"),
        months: _t("mo"),
        days: _t("d"),
        hours: _t("h"),
        minutes: _t("min"),
        seconds: _t("s"),
    }[key];
}

// Libelles longs traduits (singulier, pluriel).
function unitLabel(key, value) {
    const labels = {
        years: [_t("year"), _t("years")],
        months: [_t("month"), _t("months")],
        days: [_t("day"), _t("days")],
        hours: [_t("hour"), _t("hours")],
        minutes: [_t("minute"), _t("minutes")],
        seconds: [_t("second"), _t("seconds")],
    }[key];
    return value === 1 ? labels[0] : labels[1];
}

// Anciennete en stock : recent avant warnDays, a surveiller avant oldDays,
// ancien au-dela. Seuils des Parametres Skybox (board.warnDays /
// board.oldDays) ; ces valeurs servent si le tableau ne les a pas.
export const WARN_DAYS = 7;
export const OLD_DAYS = 30;
// Alerte (pastille rouge sur la tuile de zone) : colis en stock depuis au
// moins N jours. N vient des parametres Skybox (board.alertDays) ;
// ALERT_DAYS sert si le tableau ne l'a pas.
export const ALERT_DAYS = 25;

/** Nombre de jours (decimal) passes en stock. */
export function stockAgeDays(receivedIso, now) {
    if (!receivedIso) {
        return 0;
    }
    const start = DateTime.fromISO(receivedIso, { zone: "utc" });
    return start.isValid ? (now || serverNow()).diff(start, "days").days : 0;
}

export const AGE_LEVELS = ["fresh", "warn", "old"];

function stockAgeDiff(receivedIso, now) {
    if (!receivedIso) {
        return null;
    }
    const start = DateTime.fromISO(receivedIso, { zone: "utc" });
    if (!start.isValid) {
        return null;
    }
    const end = (now || serverNow()).setZone("utc");
    if (end <= start) {
        return {};
    }
    return end.diff(start, UNITS.map((u) => u[0])).toObject();
}

/**
 * Temps passe en stock, de la plus grande unite non nulle jusqu'aux
 * secondes, zeros compris : les tuiles du compteur ne disparaissent jamais
 * (14 days, 0 hours, 5 minutes, 0 seconds).
 * [{key: "days", value: 14, label: "days"}, {key: "hours", value: 0, ...}].
 */
export function stockAgeParts(receivedIso, now) {
    const diff = stockAgeDiff(receivedIso, now);
    if (!diff) {
        return [];
    }
    const values = UNITS.map(([key]) => Math.floor(diff[key] || 0));
    const first = values.findIndex((value) => value > 0);
    return UNITS.slice(first === -1 ? UNITS.length - 1 : first).map(([key], i, units) => {
        const value = values[UNITS.length - units.length + i];
        return { key, value, label: unitLabel(key, value) };
    });
}

/** "1 year, 2 months, 3 days, ..." (seules les unites non nulles). */
export function formatStockAge(receivedIso, now) {
    const parts = stockAgeParts(receivedIso, now);
    const nonZero = parts.filter((p) => p.value > 0);
    return (nonZero.length ? nonZero : parts).map((p) => `${p.value} ${p.label}`).join(", ");
}

/** "14j 21h" : les deux plus grandes unites non nulles. */
export function formatShortAge(receivedIso, now) {
    return stockAgeParts(receivedIso, now)
        .slice(0, 2)
        .map((p) => `${p.value}${shortUnit(p.key)}`)
        .join(" ");
}

/** Seuils d'anciennete (jours) : ceux du tableau, sinon les valeurs par defaut. */
export function ageLimits(board) {
    const warnDays = Number.isInteger(board?.warnDays) ? board.warnDays : WARN_DAYS;
    const oldDays = Number.isInteger(board?.oldDays) ? board.oldDays : OLD_DAYS;
    return { warnDays, oldDays };
}

/** Niveau d'anciennete : "fresh" | "warn" | "old" (seuils de board). */
export function stockAgeLevel(receivedIso, now, board) {
    if (!receivedIso) {
        return "fresh";
    }
    const { warnDays, oldDays } = ageLimits(board);
    const start = DateTime.fromISO(receivedIso, { zone: "utc" });
    const days = (now || serverNow()).diff(start, "days").days;
    if (days >= oldDays) {
        return "old";
    }
    return days >= warnDays ? "warn" : "fresh";
}

/** Recherche plein texte : suivi, client ou produit. */
export function itemMatchesQuery(item, query) {
    const q = (query || "").trim().toLowerCase();
    if (!q) {
        return true;
    }
    const haystack = [item.tracking, item.client, ...(item.products || []).map((p) => p.name)];
    return haystack.some((text) => (text || "").toLowerCase().includes(q));
}

/** Colis visible avec la recherche et le filtre d'anciennete du tableau. */
export function itemIsVisible(item, board) {
    if (board.age && stockAgeLevel(item.received_at, board.now, board) !== board.age) {
        return false;
    }
    return itemMatchesQuery(item, board.query);
}

/** Etat partage du tableau (horloge, filtres, colis mis en evidence). */
export function createStockBoard() {
    return reactive({
        now: serverNow(),
        query: "",
        age: null, // null | "fresh" | "warn" | "old"
        marks: {}, // id du colis -> { kind: "new" | "moved", until: ms }
    });
}

/** "Zone A1" -> "A1" ; sinon le nom, tronque pour tenir dans le panneau. */
export function zoneCode(name) {
    const raw = (name || "").trim();
    const code = raw.replace(/^zone[\s\-_.]*/i, "").trim() || raw;
    return code.slice(0, 6).toUpperCase();
}

function initials(name) {
    const words = (name || "").trim().split(/\s+/).filter(Boolean);
    if (!words.length) {
        return "?";
    }
    const letters = words.length > 1 ? words[0][0] + words[1][0] : words[0].slice(0, 2);
    return letters.toUpperCase();
}


export function isBoardFiltering(board) {
    return Boolean(board.age || (board.query || "").trim());
}

/**
 * Resume d'une zone pour l'instant board.now : anciennete de chaque colis,
 * repartition, pire niveau, colis visibles avec les filtres du tableau.
 */
export function summarizeZone(items, board) {
    const counts = { fresh: 0, warn: 0, old: 0 };
    const levels = {};
    const filtering = isBoardFiltering(board);
    const visible = [];
    let hasMark = false;
    let alertCount = 0;
    const alerts = {}; // id du colis -> true si en alerte (rouge)
    const alertDays = Number.isInteger(board.alertDays) ? board.alertDays : ALERT_DAYS;
    for (const item of items) {
        const level = stockAgeLevel(item.received_at, board.now, board);
        levels[item.id] = level;
        counts[level]++;
        if (!filtering || itemIsVisible(item, board)) {
            visible.push(item);
        }
        if (alertDays > 0 && stockAgeDays(item.received_at, board.now) >= alertDays) {
            alertCount++;
            alerts[item.id] = true;
        }
        if (board.marks[item.id]) {
            hasMark = true;
        }
    }
    // Colis tries par date de reception (les plus anciens d'abord).
    const oldest = items.find((item) => item.received_at);
    return {
        counts,
        levels,
        visible,
        filtering,
        hasMark,
        alertCount,
        alerts,
        worst: counts.old ? "old" : counts.warn ? "warn" : items.length ? "fresh" : "empty",
        mix: AGE_LEVELS.filter((level) => counts[level]).map((level) => ({
            level,
            count: counts[level],
            pct: (100 * counts[level]) / items.length,
        })),
        oldestAge: oldest ? formatShortAge(oldest.received_at, board.now) : "",
    };
}

/**
 * Une zone et ses colis : colonne du mode "Colonnes" et panneau de detail
 * du mode "Plan".
 */
export class SkyboxZoneColumn extends Component {
    static template = "skybox.ZoneColumn";
    static props = {
        name: { type: String, optional: true },
        path: { type: String, optional: true },
        items: Array,
        onClose: { type: Function, optional: true },
    };

    setup() {
        if (this.env.skyboxBoard) {
            this.board = useState(this.env.skyboxBoard);
        } else {
            this.board = useState(createStockBoard());
            onMounted(() => {
                this.timer = setInterval(() => {
                    this.board.now = serverNow();
                }, 1000);
            });
            onWillUnmount(() => clearInterval(this.timer));
        }
    }

    get zoneName() {
        return this.props.name || "";
    }

    get zoneInfo() {
        return summarizeZone(this.props.items, this.board);
    }

    mark(item) {
        const mark = this.board.marks[item.id];
        return mark ? mark.kind : "";
    }

    age(item) {
        return formatStockAge(item.received_at, this.board.now);
    }

    ageParts(item) {
        return stockAgeParts(item.received_at, this.board.now);
    }

    initials(name) {
        return initials(name);
    }

    parcelsLabel(count) {
        return _t("%s parcels", count);
    }

    inStockTitle(item) {
        return _t("In stock for %s", this.age(item));
    }

    receivedLabel(item) {
        if (!item.received_at) {
            return "";
        }
        // Affiche a l'heure locale (fuseau par defaut de l'interface).
        return DateTime.fromISO(item.received_at, { zone: "utc" })
            .setZone("default")
            .toFormat("dd/MM/yyyy HH:mm");
    }

    qty(product) {
        const q = product.qty || 0;
        return Number.isInteger(q) ? q : q.toFixed(2);
    }
}

export class SkyboxStockItemsField extends Component {
    static template = "skybox.StockItemsField";
    static components = { SkyboxZoneColumn };
    static props = { ...standardFieldProps };

    get items() {
        return this.props.record.data[this.props.name] || [];
    }
}

export const skyboxStockItemsField = {
    component: SkyboxStockItemsField,
    displayName: _t("Parcels in stock (Shiplik)"),
    supportedTypes: ["json"],
};

registry.category("fields").add("skybox_stock_items", skyboxStockItemsField);
