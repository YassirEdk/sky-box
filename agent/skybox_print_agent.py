#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Agent d'impression Skybox.

A lancer sur le PC relie a l'imprimante d'etiquettes. Il demande a Odoo
toutes les 0,5 s s'il y a des etiquettes a imprimer, les imprime
sans fenetre, puis confirme a Odoo. Python 3.8+ seulement, aucune
dependance a installer.

Installation recommandee (Windows, une seule fois) : configuration
enregistree + demarrage automatique avec Windows, relance si arret, PC
maintenu eveille, journal dans skybox_print_agent.log :
    python skybox_print_agent.py --url https://odoo.example.com --token XXX --printer "HP ..." --install
    (desinstaller : python skybox_print_agent.py --uninstall)

Exemples :
    # Test sans imprimante : enregistre les PDF dans un dossier
    python skybox_print_agent.py --url https://odoo.example.com --token XXX --dry-run

    # Linux / macOS (CUPS) : imprimante par defaut, ou nommee
    python skybox_print_agent.py --url https://odoo.example.com --token XXX --printer Zebra

    # Windows : SumatraPDF (https://www.sumatrapdfreader.org) doit etre installe
    python skybox_print_agent.py --url https://odoo.example.com --token XXX --printer "ZDesigner ZD420"

    # Lister les imprimantes installees sur ce PC
    python skybox_print_agent.py --list-printers

Les options peuvent aussi venir de variables d'environnement :
SKYBOX_URL, SKYBOX_TOKEN, SKYBOX_PRINTER, SKYBOX_DB.
"""
import argparse
import base64
import hashlib
import io
import json
import logging
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

log = logging.getLogger('skybox-print-agent')
IS_WINDOWS = platform.system() == 'Windows'
AGENT_DIR = os.path.dirname(os.path.abspath(__file__))
# SumatraPDF portable, telecharge automatiquement s'il manque (Windows).
# Empreinte SHA-256 du zip officiel : on n'execute rien d'autre.
SUMATRA_ZIP_URL = ('https://www.sumatrapdfreader.org/dl/rel/3.5.2/'
                   'SumatraPDF-3.5.2-64.zip')
SUMATRA_ZIP_SHA256 = '66ccb395c9184dce6822dfbb9970c877383b3ead6d9417b5106a844aac512989'
SUMATRA_PATHS = [
    # Version portable posee a cote de l'agent (rien a installer).
    os.path.join(AGENT_DIR, 'SumatraPDF.exe'),
    r'C:\Program Files\SumatraPDF\SumatraPDF.exe',
    r'C:\Program Files (x86)\SumatraPDF\SumatraPDF.exe',
    os.path.expandvars(r'%LOCALAPPDATA%\SumatraPDF\SumatraPDF.exe'),
]


class TokenRejected(RuntimeError):
    """Odoo refuse le jeton de l'imprimante (401)."""


class OdooClient:
    def __init__(self, url, token, db=None, timeout=30):
        self.url = url.rstrip('/')
        self.token = token
        self.db = db
        self.timeout = timeout

    def _call(self, method, path, body=None):
        url = self.url + path
        if self.db:
            url += ('&' if '?' in url else '?') + urllib.parse.urlencode({'db': self.db})
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            'X-Printer-Token': self.token,
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'User-Agent': 'skybox-print-agent/1.0',
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return json.loads(resp.read().decode() or '{}')
        except urllib.error.HTTPError as e:
            try:
                payload = json.loads(e.read().decode() or '{}')
            except ValueError:
                payload = {}
            if e.code == 401:
                # Pas d'arret : jeton regenere ou imprimante archivee, l'agent
                # reessaie (de plus en plus lentement) au lieu de devoir etre
                # relance a la main sur le PC.
                raise TokenRejected("Jeton refuse par Odoo (401) : verifiez --token "
                                    "(Skybox > Configuration > Imprimantes).")
            raise RuntimeError("HTTP %s : %s" % (e.code, payload or e.reason))

    def jobs(self):
        """(jobs, test_mode) : test_mode = bouton "Mode test" dans Odoo."""
        data = self._call('GET', '/skybox/print/jobs')
        return data.get('jobs') or [], bool(data.get('test_mode'))

    def done(self, job_id, success, message=''):
        return self._call('POST', '/skybox/print/jobs/%s/done' % job_id,
                          {'success': success, 'message': message})


def find_sumatra(explicit=None):
    candidates = [explicit] + SUMATRA_PATHS + [shutil.which('SumatraPDF')]
    # La version portable s'appelle souvent SumatraPDF-3.x-64.exe.
    try:
        candidates += sorted(os.path.join(AGENT_DIR, f) for f in os.listdir(AGENT_DIR)
                             if f.lower().startswith('sumatrapdf') and f.lower().endswith('.exe'))
    except OSError:
        pass
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def install_sumatra():
    """Telecharge SumatraPDF portable dans le dossier de l'agent.
    Retourne le chemin de SumatraPDF.exe. Leve RuntimeError en cas d'echec."""
    target = os.path.join(AGENT_DIR, 'SumatraPDF.exe')
    log.info("SumatraPDF absent : telechargement de la version portable...")
    try:
        req = urllib.request.Request(SUMATRA_ZIP_URL,
                                     headers={'User-Agent': 'skybox-print-agent/1.0'})
        with urllib.request.urlopen(req, timeout=120) as resp:
            data = resp.read()
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError("Telechargement de SumatraPDF impossible (%s). Installez-le "
                           "depuis https://www.sumatrapdfreader.org" % e)
    if hashlib.sha256(data).hexdigest() != SUMATRA_ZIP_SHA256:
        raise RuntimeError("Fichier SumatraPDF telecharge invalide (empreinte differente) : "
                           "installez-le a la main depuis https://www.sumatrapdfreader.org")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        exe = next((n for n in archive.namelist() if n.lower().endswith('.exe')), None)
        if not exe:
            raise RuntimeError("Archive SumatraPDF sans .exe")
        with archive.open(exe) as src, open(target, 'wb') as dst:
            shutil.copyfileobj(src, dst)
    log.info("SumatraPDF installe : %s", target)
    return target


_SUMATRA = {}


def ensure_sumatra(explicit=None):
    """SumatraPDF trouve sur le PC, sinon telecharge automatiquement.
    Chemin garde en memoire : pas de recherche a chaque etiquette."""
    path = _SUMATRA.get(explicit)
    if not path or not os.path.isfile(path):
        path = _SUMATRA[explicit] = find_sumatra(explicit) or install_sumatra()
    return path


def list_printers():
    if IS_WINDOWS:
        cmd = ['powershell', '-NoProfile', '-Command',
               'Get-Printer | Select-Object -ExpandProperty Name']
    else:
        cmd = ['lpstat', '-p', '-d']
    try:
        print(subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout
              or "(aucune imprimante trouvee)")
    except (OSError, subprocess.SubprocessError) as e:
        print("Impossible de lister les imprimantes : %s" % e)


def print_pdf(path, args):
    """Imprime le PDF sans fenetre. Leve RuntimeError en cas d'echec."""
    if IS_WINDOWS:
        sumatra = ensure_sumatra(args.sumatra)
        cmd = [sumatra, '-silent', '-exit-when-done',
               '-print-settings', args.print_settings]
        cmd += ['-print-to', args.printer] if args.printer else ['-print-to-default']
        cmd.append(path)
    else:
        if not shutil.which('lp'):
            raise RuntimeError("Commande 'lp' introuvable : installez CUPS")
        cmd = ['lp']
        if args.printer:
            cmd += ['-d', args.printer]
        for opt in args.lp_option or []:
            cmd += ['-o', opt]
        cmd.append(path)
    log.debug("Commande : %s", cmd)
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout or
                            "code retour %s" % result.returncode).strip())


_REPORTS = []
# Confirmation perdue = etiquette reimprimee par Odoo apres quelques minutes :
# on reessaie plusieurs fois avant d'abandonner.
REPORT_RETRIES = (2, 5, 10, 20, 40)


def report(client, job_id, success, message):
    """Confirmation a Odoo en arriere-plan : l'agent repart tout de suite
    chercher l'etiquette suivante."""
    def run():
        for attempt, wait in enumerate((0,) + REPORT_RETRIES):
            if wait:
                time.sleep(wait)
            try:
                client.done(job_id, success, message)
                return
            except (urllib.error.URLError, RuntimeError, OSError, ValueError) as e:
                log.warning("Job %s : confirmation a Odoo impossible (%s), essai %s/%s",
                            job_id, e, attempt + 1, len(REPORT_RETRIES) + 1)
        log.error("Job %s : confirmation abandonnee, Odoo le redonnera "
                  "(risque de double impression)", job_id)
    # Les confirmations terminees ne sont plus gardees en memoire.
    _REPORTS[:] = [t for t in _REPORTS if t.is_alive()]
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    _REPORTS.append(thread)


# Jobs deja imprimes (garde 7 jours, fichier a cote de l'agent) : si Odoo
# redonne un job dont la confirmation s'est perdue, il n'est pas reimprime,
# on renvoie juste la confirmation (jamais de double etiquette).
DONE_FILE = os.path.join(AGENT_DIR, 'skybox_print_agent_done.json')
DONE_KEEP_SECONDS = 7 * 24 * 3600
_DONE = {}
_RECONFIRMED = {}


def _load_done():
    try:
        with open(DONE_FILE, encoding='utf-8') as f:
            data = json.load(f)
        limit = time.time() - DONE_KEEP_SECONDS
        _DONE.update({str(k): v for k, v in data.items() if isinstance(v, (int, float)) and v > limit})
    except (OSError, ValueError, AttributeError):
        pass


def _mark_done(job_id):
    _DONE[str(job_id)] = time.time()
    limit = time.time() - DONE_KEEP_SECONDS
    for key in [k for k, v in _DONE.items() if v < limit]:
        del _DONE[key]
    tmp = DONE_FILE + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(_DONE, f)
        os.replace(tmp, DONE_FILE)
    except OSError as e:
        log.warning("Liste des jobs imprimes non enregistree : %s", e)


def handle(job, client, args, test_mode=False):
    """Imprime le job. Retourne True si une etiquette a ete traitee
    (imprimee, enregistree ou en echec), False pour un doublon ignore."""
    name = job.get('name') or job['id']
    if str(job['id']) in _DONE:
        # Deja imprime : confirmation perdue, Odoo l'a redonne. On renvoie la
        # confirmation (au plus une fois par minute), jamais l'etiquette.
        last = _RECONFIRMED.get(str(job['id']), 0)
        if time.time() - last >= 60:
            _RECONFIRMED[str(job['id'])] = time.time()
            report(client, job['id'], True, "Deja imprime par l'agent (confirmation renvoyee, "
                                            "pas de 2e etiquette)")
            log.info("%s : deja imprime, pas de reimpression (confirmation renvoyee)", name)
        return False
    start = time.monotonic()
    pdf = base64.b64decode(job.get('pdf_base64') or '')
    if not pdf.startswith(b'%PDF'):
        report(client, job['id'], False, "Le fichier recu n'est pas un PDF")
        log.error("%s : le fichier recu n'est pas un PDF", name)
        return
    filename = os.path.basename(job.get('filename') or 'etiquette_%s.pdf' % job['id'])
    if args.dry_run or test_mode:
        os.makedirs(args.output_dir, exist_ok=True)
        path = os.path.abspath(os.path.join(args.output_dir, filename))
        with open(path, 'wb') as f:
            f.write(pdf)
        report(client, job['id'], True, "Mode test : PDF enregistre sur le PC dans %s" % path)
        log.info("%s : enregistre dans %s (mode test)", name, path)
        return
    fd, path = tempfile.mkstemp(prefix='skybox_', suffix='.pdf')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(pdf)
        print_pdf(path, args)
    except Exception as e:  # imprimante absente, bourrage, pilote...
        report(client, job['id'], False, str(e)[:400])
        log.error("%s : echec d'impression : %s", name, e)
        return
    finally:
        # SumatraPDF/lp ont deja lu le fichier quand la commande rend la main.
        try:
            os.remove(path)
        except OSError:
            pass
    took = time.monotonic() - start
    _mark_done(job['id'])
    report(client, job['id'], True, "Imprime sur %s (envoi a l'imprimante en %.1f s)"
           % (args.printer or "l'imprimante par defaut", took))
    log.info("%s : imprime (%.1f s)", name, took)


# ----------------------------------------------------------------------
# Fonctionnement en continu (des mois sans intervention)
# ----------------------------------------------------------------------
CONFIG_FILE = os.path.join(AGENT_DIR, 'skybox_print_agent.json')
LOG_FILE = os.path.join(AGENT_DIR, 'skybox_print_agent.log')
TASK_NAME = 'Skybox Print Agent'
CONFIG_KEYS = ('url', 'token', 'db', 'printer', 'interval', 'print_settings', 'sumatra')


def load_config():
    try:
        with open(CONFIG_FILE, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(args):
    data = {k: getattr(args, k) for k in CONFIG_KEYS if getattr(args, k, None) not in (None, '')}
    with open(CONFIG_FILE, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    log.info("Configuration enregistree : %s", CONFIG_FILE)


def setup_logging(verbose):
    """Journal dans un fichier tournant (5 Mo x 5 : jamais de disque plein)
    + la console quand il y en a une (pas avec pythonw)."""
    from logging.handlers import RotatingFileHandler
    level = logging.DEBUG if verbose else logging.INFO
    fmt = logging.Formatter('%(asctime)s %(levelname)s %(message)s')
    root = logging.getLogger()
    root.setLevel(level)
    try:
        fh = RotatingFileHandler(LOG_FILE, maxBytes=5 * 1024 * 1024, backupCount=5,
                                 encoding='utf-8')
        fh.setFormatter(fmt)
        root.addHandler(fh)
    except OSError:
        pass
    if sys.stderr is not None:
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root.addHandler(sh)


def keep_awake():
    """Windows : le PC ne se met pas en veille tant que l'agent tourne
    (l'ecran peut s'eteindre)."""
    if not IS_WINDOWS:
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    except Exception as e:  # noqa: BLE001
        log.warning("Mise en veille non bloquee : %s", e)


_LOCK = []


def single_instance(token):
    """Un seul agent par imprimante sur ce PC (port local reserve, libere
    automatiquement si l'agent s'arrete). Retourne False si deja lance."""
    import socket
    port = 47000 + int(hashlib.sha1((token or '').encode()).hexdigest()[:4], 16) % 2000
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(('127.0.0.1', port))
        sock.listen(1)
    except OSError:
        sock.close()
        return False
    _LOCK.append(sock)
    return True


def install_task():
    """Windows : tache planifiee "Skybox Print Agent" - demarre a l'ouverture
    de session, relancee toutes les minutes si elle s'arrete, et toutes les
    5 minutes en garde-fou (un seul agent grace au verrou), sans limite de
    duree, sans fenetre (pythonw)."""
    if not IS_WINDOWS:
        raise SystemExit("--install : Windows seulement (Linux : utilisez systemd).")
    pythonw = os.path.join(os.path.dirname(sys.executable), 'pythonw.exe')
    exe = pythonw if os.path.isfile(pythonw) else sys.executable
    script = os.path.abspath(__file__)
    ps = r'''
$ErrorActionPreference = 'Stop'
$a = New-ScheduledTaskAction -Execute '{exe}' -Argument '"{script}"' -WorkingDirectory '{wd}'
$t1 = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$t2 = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5) -RepetitionDuration (New-TimeSpan -Days 3650)
$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName '{task}' -Action $a -Trigger @($t1, $t2) -Settings $s -Force | Out-Null
Start-ScheduledTask -TaskName '{task}'
'''.format(exe=exe.replace("'", "''"), script=script.replace("'", "''"),
           wd=AGENT_DIR.replace("'", "''"), task=TASK_NAME)
    result = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', ps],
                            capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise SystemExit("Installation de la tache impossible :\n%s" % (result.stderr or result.stdout))
    print("Tache '%s' installee et demarree : l'agent tourne en arriere-plan, demarre "
          "avec Windows et redemarre tout seul. Journal : %s" % (TASK_NAME, LOG_FILE))


def uninstall_task():
    if not IS_WINDOWS:
        raise SystemExit("--uninstall : Windows seulement.")
    subprocess.run(['powershell', '-NoProfile', '-Command',
                    "Stop-ScheduledTask -TaskName '%s' -ErrorAction SilentlyContinue; "
                    "Unregister-ScheduledTask -TaskName '%s' -Confirm:$false" % (TASK_NAME, TASK_NAME)],
                   timeout=60)
    print("Tache '%s' supprimee." % TASK_NAME)


def poll_forever(client, args):
    """Boucle principale. Aucune erreur ne l'arrete : elle est journalisee
    et l'agent reessaie (de plus en plus lentement si Odoo est injoignable,
    au plus 30 s)."""
    errors = 0
    printed = 0
    heartbeat = time.monotonic()
    while True:
        jobs = []
        try:
            jobs, test_mode = client.jobs()
            worked = False
            for job in jobs:
                if handle(job, client, args, test_mode) is not False:
                    worked = True
                    printed += 1
            # Rien de nouveau (doublons seulement) : pas de nouvelle demande
            # immediate, on attend l'intervalle normal.
            if not worked:
                jobs = []
            if errors:
                log.info("Connexion a Odoo retablie")
            errors = 0
        except TokenRejected as e:
            errors += 1
            log.error("%s", e)
        except Exception as e:  # noqa: BLE001 - reseau, Odoo, PDF... : on continue
            errors += 1
            if isinstance(e, (urllib.error.URLError, OSError, RuntimeError, ValueError)):
                log.warning("Odoo injoignable (%s), nouvel essai...", e)
            else:
                log.exception("Erreur inattendue, l'agent continue")
        if args.once:
            for thread in _REPORTS:
                thread.join(timeout=30)
            return
        if time.monotonic() - heartbeat >= 3600:
            heartbeat = time.monotonic()
            log.info("Agent actif : %s etiquette(s) traitee(s) depuis le demarrage", printed)
        if jobs and not errors:
            continue  # etiquettes en rafale : on redemande sans attendre
        time.sleep(min(args.interval * (2 ** min(errors, 6)), 30) if errors else args.interval)


def main():
    cfg = load_config()
    parser = argparse.ArgumentParser(description="Agent d'impression Skybox")
    parser.add_argument('--url', default=os.environ.get('SKYBOX_URL') or cfg.get('url'),
                        help="Adresse d'Odoo, ex : https://odoo.example.com")
    parser.add_argument('--token', default=os.environ.get('SKYBOX_TOKEN') or cfg.get('token'),
                        help="Jeton de l'imprimante (Skybox > Configuration > Imprimantes)")
    parser.add_argument('--db', default=os.environ.get('SKYBOX_DB') or cfg.get('db'),
                        help="Base Odoo (seulement s'il y en a plusieurs)")
    parser.add_argument('--printer', default=os.environ.get('SKYBOX_PRINTER') or cfg.get('printer'),
                        help="Nom de l'imprimante sur ce PC (defaut : imprimante par defaut)")
    parser.add_argument('--interval', type=float, default=float(cfg.get('interval') or 0.5),
                        help="Secondes entre deux verifications (defaut : 0.5)")
    parser.add_argument('--dry-run', action='store_true',
                        help="N'imprime pas : enregistre les PDF dans --output-dir")
    parser.add_argument('--output-dir', default='etiquettes_test')
    parser.add_argument('--once', action='store_true',
                        help="Une seule verification puis quitte")
    parser.add_argument('--sumatra', default=cfg.get('sumatra'), help="Chemin de SumatraPDF.exe (Windows)")
    parser.add_argument('--print-settings', default=cfg.get('print_settings') or 'noscale',
                        help="Reglages SumatraPDF (Windows), ex : noscale, fit")
    parser.add_argument('--lp-option', action='append',
                        help="Option CUPS (Linux), ex : --lp-option fit-to-page")
    parser.add_argument('--list-printers', action='store_true',
                        help="Affiche les imprimantes installees puis quitte")
    parser.add_argument('--save-config', action='store_true',
                        help="Enregistre url / token / imprimante dans skybox_print_agent.json")
    parser.add_argument('--install', action='store_true',
                        help="Windows : enregistre la configuration et installe le demarrage "
                             "automatique (tache planifiee, relance si arret)")
    parser.add_argument('--uninstall', action='store_true',
                        help="Windows : supprime le demarrage automatique")
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args()

    setup_logging(args.verbose)
    if args.list_printers:
        list_printers()
        return
    if args.uninstall:
        uninstall_task()
        return
    if not args.url or not args.token:
        parser.error("--url et --token sont obligatoires (ou dans skybox_print_agent.json)")
    if args.save_config or args.install:
        save_config(args)
    if args.install:
        install_task()
        return
    if not args.once and not single_instance(args.token):
        log.info("Un agent tourne deja pour cette imprimante sur ce PC : arret.")
        return

    keep_awake()
    _load_done()
    if IS_WINDOWS and not args.dry_run:
        # Des le demarrage : la premiere etiquette n'attend pas le telechargement.
        try:
            log.info("SumatraPDF : %s", ensure_sumatra(args.sumatra))
        except RuntimeError as e:
            log.error("%s", e)
    client = OdooClient(args.url, args.token, args.db)
    log.info("Agent demarre : %s, imprimante %s, verification toutes les %s s%s", args.url,
             args.printer or "par defaut", args.interval, " (TEST --dry-run)" if args.dry_run else "")
    # Garde-fou ultime : meme une erreur imprevue hors de la boucle ne
    # l'arrete pas, elle redemarre apres 5 s.
    while True:
        try:
            poll_forever(client, args)
            return
        except Exception:  # noqa: BLE001
            log.exception("Boucle principale arretee, redemarrage dans 5 s")
            time.sleep(5)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
