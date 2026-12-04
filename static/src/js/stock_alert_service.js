/** @odoo-module **/
/**
 * Rappel "colis anciens" : a l'ouverture d'Odoo (connexion ou rechargement)
 * puis toutes les 5 minutes, une notification (coin haut droit, sans bloquer
 * l'ecran) par colis en stock depuis au moins N jours (Parametres Skybox >
 * Stock).
 *  - OK (ou fermeture) : ce colis est rappele au prochain passage (5 min) ;
 *  - Ne plus me rappeler : ce colis n'est plus jamais rappele a cet
 *    utilisateur (skybox.stock.alert.dismiss).
 * Une notification deja affichee n'est pas dupliquee. Plusieurs onglets
 * ouverts : un seul fait le rappel (verrou localStorage).
 */
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { escape } from "@web/core/utils/strings";
import { markup } from "@odoo/owl";
import { formatShortAge } from "@skybox_custom/js/stock_items_field";

const MODEL = "skybox.stock.alert.dismiss";
const REMIND_MS = 5 * 60 * 1000;
const POLL_MS = 30 * 1000;
const FIRST_CHECK_MS = 3000;
// Duree de l'animation de sortie (voir sk-an-out dans skybox.css).
const LEAVE_MS = 250;
// Decalage entre deux notifications qui arrivent ensemble.
const STAGGER_MS = 120;
// Prochain rappel autorise (tous onglets confondus).
const NEXT_KEY = "skybox.stock_alert.next";

function readNext() {
    try {
        return Number(window.localStorage.getItem(NEXT_KEY)) || 0;
    } catch {
        return 0;
    }
}

function writeNext(timestamp) {
    try {
        window.localStorage.setItem(NEXT_KEY, String(timestamp));
    } catch {
        // Stockage indisponible : chaque onglet gere son propre rythme.
    }
}

export const skyboxStockAlertService = {
    dependencies: ["orm", "notification"],

    start(env, { orm, notification }) {
        // Colis dont la notification est affichee : id -> fonction de fermeture.
        const shown = new Map();
        let localNext = 0;

        /** Ferme avec l'animation de sortie (Odoo retire sinon la carte d'un coup). */
        function closeAnimated(id, close) {
            const el = document.querySelector(`.o_skybox_an_${id}`);
            if (!el || el.classList.contains("o_skybox_an_leaving")) {
                if (!el) {
                    close();
                }
                return;
            }
            el.style.setProperty("--sk-an-height", `${el.offsetHeight}px`);
            el.classList.add("o_skybox_an_leaving");
            setTimeout(close, LEAVE_MS);
        }

        // Bouton x d'Odoo : meme animation de sortie.
        document.addEventListener(
            "click",
            (ev) => {
                const button = ev.target.closest(".o_skybox_alert_notif .o_notification_close");
                if (!button) {
                    return;
                }
                const match = button
                    .closest(".o_skybox_alert_notif")
                    .className.match(/o_skybox_an_(\d+)/);
                const close = match && shown.get(Number(match[1]));
                if (close) {
                    ev.preventDefault();
                    ev.stopImmediatePropagation();
                    closeAnimated(Number(match[1]), close);
                }
            },
            true
        );

        /** Contenu de la notification (HTML echappe) : suivi + zone, age, client. */
        function alertBody(alert) {
            const details = [alert.zone, formatShortAge(alert.received_at), alert.client]
                .filter(Boolean)
                .map(escape)
                .join(" · ");
            return markup(
                `<div class="fw-bold">${escape(alert.tracking)}</div>` +
                    `<div class="text-muted small">${details}</div>`
            );
        }

        function notify(alert, days) {
            let close = () => {};
            close = notification.add(alertBody(alert), {
                title: _t("Parcels in stock for %s days or more", days),
                type: "danger",
                className: `o_skybox_alert_notif o_skybox_an_${alert.id}`,
                sticky: true,
                buttons: [
                    {
                        name: "OK",
                        primary: true,
                        onClick: () => closeAnimated(alert.id, close),
                    },
                    {
                        name: _t("Do not remind me again"),
                        onClick: async () => {
                            await orm.call(MODEL, "skybox_dismiss", [[alert.id]]);
                            closeAnimated(alert.id, close);
                        },
                    },
                ],
                onClose: () => shown.delete(alert.id),
            });
            shown.set(alert.id, close);
        }

        async function check(force = false) {
            const now = Date.now();
            if (!force && (document.hidden || now < Math.max(readNext(), localNext))) {
                return;
            }
            localNext = now + REMIND_MS;
            writeNext(localNext);
            let result;
            try {
                result = await orm.silent.call(MODEL, "skybox_get_alerts", []);
            } catch {
                return; // serveur injoignable : prochain essai au prochain cycle
            }
            const fresh = (result?.alerts || []).filter((alert) => !shown.has(alert.id));
            fresh.forEach((alert, index) => {
                shown.set(alert.id, () => {}); // reserve : pas de doublon pendant le decalage
                setTimeout(() => notify(alert, result.days), index * STAGGER_MS);
            });
        }

        // A l'ouverture d'Odoo : toujours verifier, puis toutes les 5 minutes.
        setTimeout(() => check(true), FIRST_CHECK_MS);
        setInterval(() => check(false), POLL_MS);
    },
};

registry.category("services").add("skybox_stock_alert", skyboxStockAlertService);
