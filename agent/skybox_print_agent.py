#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Agent d'impression Skybox.

A lancer sur le PC relie a l'imprimante d'etiquettes. Il demande a Odoo
chaque seconde s'il y a des etiquettes a imprimer, les imprime
sans fenetre, puis confirme a Odoo. Python 3.8+ seulement, aucune
dependance a installer.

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


def handle(job, client, args, test_mode=False):
    name = job.get('name') or job['id']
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
    report(client, job['id'], True, "Imprime sur %s (envoi a l'imprimante en %.1f s)"
           % (args.printer or "l'imprimante par defaut", took))
    log.info("%s : imprime (%.1f s)", name, took)


def main():
    parser = argparse.ArgumentParser(description="Agent d'impression Skybox")
    parser.add_argument('--url', default=os.environ.get('SKYBOX_URL'),
                        help="Adresse d'Odoo, ex : https://odoo.example.com")
    parser.add_argument('--token', default=os.environ.get('SKYBOX_TOKEN'),
                        help="Jeton de l'imprimante (Skybox > Configuration > Imprimantes)")
    parser.add_argument('--db', default=os.environ.get('SKYBOX_DB'),
                        help="Base Odoo (seulement s'il y en a plusieurs)")
    parser.add_argument('--printer', default=os.environ.get('SKYBOX_PRINTER'),
                        help="Nom de l'imprimante sur ce PC (defaut : imprimante par defaut)")
    parser.add_argument('--interval', type=float, default=1,
                        help="Secondes entre deux verifications (defaut : 1)")
    parser.add_argument('--dry-run', action='store_true',
                        help="N'imprime pas : enregistre les PDF dans --output-dir")
    parser.add_argument('--output-dir', default='etiquettes_test')
    parser.add_argument('--once', action='store_true',
                        help="Une seule verification puis quitte")
    parser.add_argument('--sumatra', help="Chemin de SumatraPDF.exe (Windows)")
    parser.add_argument('--print-settings', default='noscale',
                        help="Reglages SumatraPDF (Windows), ex : noscale, fit")
    parser.add_argument('--lp-option', action='append',
                        help="Option CUPS (Linux), ex : --lp-option fit-to-page")
    parser.add_argument('--list-printers', action='store_true',
                        help="Affiche les imprimantes installees puis quitte")
    parser.add_argument('-v', '--verbose', action='store_true')
    args = parser.parse_args()

    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format='%(asctime)s %(levelname)s %(message)s')
    if args.list_printers:
        list_printers()
        return
    if not args.url or not args.token:
        parser.error("--url et --token sont obligatoires")

    if IS_WINDOWS and not args.dry_run:
        # Des le demarrage : la premiere etiquette n'attend pas le telechargement.
        try:
            log.info("SumatraPDF : %s", ensure_sumatra(args.sumatra))
        except RuntimeError as e:
            log.error("%s", e)
    client = OdooClient(args.url, args.token, args.db)
    log.info("Agent demarre : %s, imprimante %s%s", args.url,
             args.printer or "par defaut", " (TEST --dry-run)" if args.dry_run else "")
    errors = 0
    while True:
        jobs = []
        try:
            jobs, test_mode = client.jobs()
            for job in jobs:
                handle(job, client, args, test_mode)
            if errors:
                log.info("Connexion a Odoo retablie")
            errors = 0
        except (urllib.error.URLError, RuntimeError, OSError, ValueError) as e:
            errors += 1
            # Odoo injoignable : on reessaie, de plus en plus lentement (max 60 s).
            log.warning("Odoo injoignable (%s), nouvel essai...", e)
        if args.once:
            for thread in _REPORTS:
                thread.join(timeout=30)
            break
        if jobs and not errors:
            continue  # etiquettes en rafale : on redemande sans attendre
        time.sleep(min(args.interval * (2 ** min(errors, 5)), 60) if errors else args.interval)


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
