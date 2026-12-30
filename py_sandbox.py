#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
py_sandbox.py — exécution Python encadrée pour agent_groq_ng.py

Deux niveaux, tous deux sans interpréteur lancé à la volée par le modèle sur le système :

1. BAC À SABLE (autonome) : le code écrit par l'agent s'exécute dans bubblewrap (bwrap) :
     - aucun accès au réseau,
     - aucun accès à votre dossier personnel, ni à vos clés, jetons, mots de passe, configurations,
     - seul dossier inscriptible : « sandbox/ » (vu comme /work),
     - dossiers de données en lecture seule (vus comme /data/<nom>) : liste dans config.yaml (sandbox_ro_dirs),
     - limites de temps, de mémoire, de taille de fichier ; processus tué en bloc si dépassement.
   Si bwrap est absent, rien n'est exécuté (jamais de repli sans isolation).

2. SCRIPTS APPROUVÉS (hors bac à sable) : un script existant (projet ou script écrit dans le bac à sable) peut être
   autorisé UNE FOIS par l'utilisateur, après affichage du code. Il est enregistré avec son empreinte SHA-256 ;
   l'agent peut ensuite le relancer avec des options contrôlées, tant que le fichier n'a pas changé.
   Un fichier modifié est refusé jusqu'à nouvelle approbation. Limite : seule l'empreinte du fichier lui-même est
   vérifiée, pas celle des modules qu'il importe.

Ce module ne contient aucune décision d'autonomie : c'est agent_groq_ng.py qui impose la confirmation d'une approbation.
"""

import hashlib
import json
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

# ── Réglages ─────────────────────────────────────────────────────────────────
SANDBOX_TIMEOUT_S   = 60            # durée maximale d'un script dans le bac à sable
HOST_TIMEOUT_S      = 300           # durée maximale d'un script approuvé
MEM_LIMIT_BYTES     = 3 * 1024**3   # espace d'adressage maximal (pandas/numpy réservent beaucoup de mémoire virtuelle)
FILE_LIMIT_BYTES    = 100 * 1024**2 # taille maximale d'un fichier écrit
SANDBOX_MAX_BYTES   = 300 * 1024**2 # taille totale tolérée de sandbox/ (au-delà : avertissement)
OUTPUT_CAP          = 2500          # caractères renvoyés à l'agent
CODE_MAX_CHARS      = 40_000
TMP_KEEP_DAYS       = 1             # scripts sans nom (« tmp_* ») : conservés 1 jour pour relire ce qui a tourné, puis supprimés
APPROVE_MAX_BYTES   = 200_000
ARG_RE              = re.compile(r"^[\w./:=,@%+-]{1,80}$")
NAME_RE             = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,40}$")
MAX_ARGS            = 12

_SENSITIVE = (".groq_config", ".telegram_config", ".ssh", ".gnupg", ".env", "id_rsa", "id_ed25519",
              "credentials", "secret", ".netrc", ".aws", "token", "password", "passwd")

_cfg = {"base": None, "workspace": None, "home": Path.home(), "ro_dirs": [], "projects": None}


def configure(base_dir, workspace_dir, ro_dirs=None, home=None):
    """À appeler par l'agent au démarrage : base_dir = .myagent, workspace_dir = .myagent/workspace."""
    _cfg["base"] = Path(base_dir)
    _cfg["workspace"] = Path(workspace_dir)
    _cfg["home"] = Path(home) if home else Path.home()
    _cfg["projects"] = _cfg["home"] / "Projects"
    _cfg["ro_dirs"] = [Path(os.path.expanduser(str(d))) for d in (ro_dirs or [])]


def sandbox_dir() -> Path:
    d = _cfg["workspace"] / "sandbox"
    d.mkdir(parents=True, exist_ok=True)
    return d


def registry_path() -> Path:
    return _cfg["base"] / "approved_scripts.json"


# ── Disponibilité du bac à sable ─────────────────────────────────────────────
def bwrap_path():
    return shutil.which("bwrap")


def sandbox_available() -> tuple:
    """(ok, message)."""
    if bwrap_path() is None:
        return False, "bubblewrap (bwrap) est absent : sudo apt install bubblewrap"
    return True, "bwrap présent"


def _truncate(text: str, cap: int = OUTPUT_CAP) -> str:
    text = (text or "").strip()
    return text if len(text) <= cap else text[:cap] + f"\n… ({len(text) - cap} caractères non affichés)"


# ── Construction de la commande bwrap ────────────────────────────────────────
def _python_real() -> str:
    return os.path.realpath(sys.executable)


def _site_dirs() -> list:
    """Dossiers de paquets de l'utilisateur (pandas, matplotlib…) à monter en lecture seule."""
    out = []
    ver = f"python{sys.version_info.major}.{sys.version_info.minor}"
    user_site = _cfg["home"] / ".local" / "lib" / ver / "site-packages"
    if user_site.is_dir():
        out.append(user_site)
    return out


def _bwrap_cmd(script_in_work: str, args: list, ro_dirs: list) -> list:
    py = _python_real()
    cmd = [bwrap_path(), "--ro-bind", "/usr", "/usr"]
    for p in ("/bin", "/sbin", "/lib", "/lib64"):            # liens vers /usr (Debian récent) ou vrais dossiers
        if os.path.islink(p):
            cmd += ["--symlink", os.readlink(p), p]
        elif os.path.isdir(p):
            cmd += ["--ro-bind", p, p]
    if not py.startswith("/usr/"):                           # interpréteur hors /usr (ex. /usr/local est dans /usr ; venv ailleurs)
        root = str(Path(py).parent.parent)
        cmd += ["--ro-bind", root, root]
    for d in _site_dirs():
        cmd += ["--ro-bind", str(d), str(d)]
    for d in ro_dirs:
        if d.is_dir() and not _is_sensitive(d):
            cmd += ["--ro-bind", str(d), f"/data/{d.name}"]
    ws = _cfg["workspace"]
    if ws and ws.is_dir():
        cmd += ["--ro-bind", str(ws), "/workspace"]
    cmd += ["--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--bind", str(sandbox_dir()), "/work", "--chdir", "/work",
            "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
            "--setenv", "PATH", "/usr/local/bin:/usr/bin:/bin",
            "--setenv", "HOME", str(_cfg["home"]),
            "--setenv", "LANG", "C.UTF-8",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1",
            "--setenv", "MPLBACKEND", "Agg",
            "--setenv", "MPLCONFIGDIR", "/tmp/mpl",
            "--", py, script_in_work] + list(args)
    return cmd


def _limits():
    resource.setrlimit(resource.RLIMIT_AS, (MEM_LIMIT_BYTES, MEM_LIMIT_BYTES))
    resource.setrlimit(resource.RLIMIT_FSIZE, (FILE_LIMIT_BYTES, FILE_LIMIT_BYTES))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


def _run_group(cmd, timeout, cwd=None, preexec=None, env=None) -> tuple:
    """Lance cmd dans son propre groupe de processus et le tue en bloc après `timeout` secondes.
    Renvoie (code, sortie, timeout_dépassé)."""
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            errors="replace", shell=False, cwd=cwd, env=env,
                            start_new_session=True, preexec_fn=preexec)
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out or "", False
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        out, _ = proc.communicate()
        return -9, out or "", True


def _snapshot(d: Path) -> dict:
    snap = {}
    for p in d.rglob("*"):
        if p.is_file():
            try:
                st = p.stat()
                snap[str(p.relative_to(d))] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
    return snap


def _dir_size(d: Path) -> int:
    total = 0
    for p in d.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def _cleanup_tmp():
    limit = time.time() - TMP_KEEP_DAYS * 86400
    for p in sandbox_dir().glob("tmp_*.py"):
        try:
            if p.stat().st_mtime < limit:
                p.unlink()
        except OSError:
            pass


# ── Niveau 1 : bac à sable ───────────────────────────────────────────────────
def run_in_sandbox(code=None, name=None, args=None) -> str:
    """Exécute `code` (écrit dans sandbox/<name>.py) ou le script existant sandbox/<name>.py."""
    ok, msg = sandbox_available()
    if not ok:
        return f"❌ Exécution impossible : {msg}"
    args = [str(a) for a in (args or [])]
    if len(args) > MAX_ARGS or not all(ARG_RE.match(a) for a in args):
        return "❌ Options refusées (12 maximum, caractères simples seulement)."
    d = sandbox_dir()
    _cleanup_tmp()
    if code is not None:
        if len(code) > CODE_MAX_CHARS:
            return f"❌ Code trop long ({len(code)} caractères, maximum {CODE_MAX_CHARS})."
        stem = (name or "").strip()
        if stem.endswith(".py"):
            stem = stem[:-3]
        if not stem:
            stem = "tmp_" + datetime.now().strftime("%Y%m%d_%H%M%S")
        if not NAME_RE.match(stem):
            return "❌ Nom de script invalide (lettres, chiffres, _ et - seulement)."
        (d / f"{stem}.py").write_text(code, encoding="utf-8")
    else:
        stem = (name or "").strip()
        if stem.endswith(".py"):
            stem = stem[:-3]
        if not NAME_RE.match(stem) or not (d / f"{stem}.py").is_file():
            return f"❌ Script « {name} » introuvable dans le bac à sable."
    before = _snapshot(d)
    t0 = time.monotonic()
    cmd = _bwrap_cmd(f"/work/{stem}.py", args, _cfg["ro_dirs"])
    try:
        code_ret, out, timed_out = _run_group(cmd, SANDBOX_TIMEOUT_S, preexec=_limits)
    except OSError as e:
        return f"❌ Lancement impossible : {e}"
    dur = time.monotonic() - t0
    after = _snapshot(d)
    produced = sorted(k for k, v in after.items() if before.get(k) != v and k != f"{stem}.py")
    if "bwrap:" in out and code_ret != 0 and not out.strip().startswith("Traceback"):
        out += "\n(si l'erreur vient de bwrap : voir /py check)"
    head = ("⏱️ Interrompu : durée maximale de %d s dépassée." % SANDBOX_TIMEOUT_S) if timed_out else \
           ("✅" if code_ret == 0 else f"❌ (code {code_ret})") + f" {stem}.py — {dur:.1f} s, bac à sable (sans réseau)"
    parts = [head, "```", _truncate(out) or "(aucune sortie)", "```"]
    if produced:
        parts.append("📁 Fichiers produits (dans le bac à sable) : " + ", ".join(produced[:12])
                     + (f" … (+{len(produced) - 12})" if len(produced) > 12 else ""))
    if _dir_size(d) > SANDBOX_MAX_BYTES:
        parts.append(f"⚠️ Le bac à sable dépasse {SANDBOX_MAX_BYTES // 1024**2} Mo : à nettoyer ({d}).")
    return "\n".join(parts)


# ── Niveau 2 : scripts approuvés ─────────────────────────────────────────────
def _is_sensitive(path) -> bool:
    s = str(path).lower()
    return any(p in s for p in _SENSITIVE)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_registry() -> dict:
    try:
        data = json.loads(registry_path().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_registry(reg: dict):
    p = registry_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def resolve_script(ref: str):
    """Nom nu → sandbox/<nom>.py ; chemin → doit être un .py sous ~/Projects ou dans le bac à sable.
    Renvoie (Path | None, erreur | None)."""
    ref = (ref or "").strip()
    if not ref:
        return None, "nom ou chemin de script attendu"
    if "/" not in ref and "~" not in ref:
        stem = ref[:-3] if ref.endswith(".py") else ref
        if not NAME_RE.match(stem):
            return None, "nom de script invalide"
        path = sandbox_dir() / f"{stem}.py"
    else:
        path = Path(os.path.expanduser(ref))
    try:
        real = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None, f"fichier introuvable : {ref}"
    allowed = [sandbox_dir().resolve(), (_cfg["projects"]).resolve()]
    if not any(real == a or a in real.parents for a in allowed):
        return None, "le script doit se trouver sous ~/Projects ou dans le bac à sable"
    if real.suffix != ".py" or not real.is_file():
        return None, "seuls les fichiers .py sont acceptés"
    if _is_sensitive(real):
        return None, "chemin sensible refusé"
    if real.stat().st_size > APPROVE_MAX_BYTES:
        return None, f"script trop gros (> {APPROVE_MAX_BYTES // 1000} Ko)"
    return real, None


def preview_approval(ref: str, description: str = "") -> str:
    """Texte montré à l'utilisateur avant confirmation : chemin, empreinte, début du code."""
    path, err = resolve_script(ref)
    if err:
        return f"❌ Approbation impossible : {err}"
    text = path.read_text(encoding="utf-8", errors="replace")
    lines = text.splitlines()
    shown = "\n".join(lines[:40])
    if len(shown) > 2500:                       # l'aperçu doit tenir dans un message de confirmation (Telegram : 4096 car.)
        shown = shown[:2500]
    more = f"\n… (aperçu partiel : {len(lines)} lignes au total, sha256 complet {_sha256(path)})" if (len(lines) > 40 or len(shown) >= 2500) else ""
    reg = load_registry()
    known = reg.get(path.stem)
    note = ""
    if known and known.get("path") == str(path):
        note = "\n⚠️ Ce script était déjà approuvé : son contenu a changé depuis." if known.get("sha256") != _sha256(path) else \
               "\nℹ️ Déjà approuvé, contenu identique."
    return (f"🔐 Autoriser l'agent à lancer **hors bac à sable** (réseau et fichiers de votre compte accessibles) :\n"
            f"   {path}  ({len(lines)} lignes, sha256 {_sha256(path)[:16]}…){note}\n"
            f"   Objet annoncé : {description or '(non précisé)'}\n"
            f"   Il pourra ensuite le relancer seul, avec des options simples, tant que le fichier ne change pas.\n"
            f"```\n{shown}{more}\n```")


def approve(ref: str, description: str = "") -> str:
    """Enregistre le script (appelé APRÈS confirmation humaine par agent_groq_ng.py)."""
    path, err = resolve_script(ref)
    if err:
        return f"❌ Approbation impossible : {err}"
    reg = load_registry()
    name = path.stem
    if name in reg and reg[name].get("path") != str(path):
        return f"❌ Un autre script porte déjà le nom « {name} » ({reg[name].get('path')}) : /py revoke {name} d'abord."
    reg[name] = {"path": str(path), "sha256": _sha256(path), "description": (description or "")[:200],
                 "approved": datetime.now().strftime("%Y-%m-%d %H:%M")}
    _save_registry(reg)
    return f"✅ Script « {name} » approuvé (sha256 {reg[name]['sha256'][:16]}…). Lancement : python name={name}."


def revoke(name: str) -> str:
    reg = load_registry()
    if name not in reg:
        return f"❌ Aucun script approuvé nommé « {name} »."
    del reg[name]
    _save_registry(reg)
    return f"🗑 Approbation de « {name} » retirée."


def is_approved(name: str) -> bool:
    return (name or "").strip() in load_registry()


def run_approved(name: str, args=None) -> str:
    name = (name or "").strip()
    reg = load_registry()
    entry = reg.get(name)
    if entry is None:
        return f"❌ « {name} » n'est pas un script approuvé."
    args = [str(a) for a in (args or [])]
    if len(args) > MAX_ARGS or not all(ARG_RE.match(a) for a in args):
        return "❌ Options refusées (12 maximum, caractères simples seulement)."
    path = Path(entry["path"])
    if not path.is_file():
        return f"❌ Fichier introuvable : {path}"
    if _sha256(path) != entry["sha256"]:
        return (f"⛔ « {name} » a été modifié depuis son approbation : lancement refusé.\n"
                f"   Relisez-le puis redemandez l'approbation (py_approve).")
    t0 = time.monotonic()
    try:
        code_ret, out, timed_out = _run_group([sys.executable, str(path)] + args, HOST_TIMEOUT_S, cwd=str(path.parent))
    except OSError as e:
        return f"❌ Lancement impossible : {e}"
    dur = time.monotonic() - t0
    head = (f"⏱️ Interrompu : durée maximale de {HOST_TIMEOUT_S} s dépassée.") if timed_out else \
           ("✅" if code_ret == 0 else f"❌ (code {code_ret})") + f" {name} — {dur:.1f} s, script approuvé (hors bac à sable)"
    return "\n".join([head, "```", _truncate(out) or "(aucune sortie)", "```"])


def list_text() -> str:
    ok, msg = sandbox_available()
    lines = [("✅" if ok else "❌") + f" Bac à sable : {msg}"]
    ro = [str(d) for d in _cfg["ro_dirs"] if d.is_dir()]
    lines.append("   Données en lecture seule : " + (", ".join(f"/data/{Path(d).name}" for d in ro) or "(aucune)"))
    lines.append(f"   Dossier de travail : {sandbox_dir()}")
    reg = load_registry()
    if not reg:
        lines.append("Scripts approuvés (hors bac à sable) : aucun.")
    else:
        lines.append("Scripts approuvés (hors bac à sable) :")
        for n, e in sorted(reg.items()):
            p = Path(e["path"])
            etat = "✅ intact" if p.is_file() and _sha256(p) == e["sha256"] else "⛔ modifié ou absent"
            lines.append(f"   • {n} — {etat} — {e.get('description') or p}")
    return "\n".join(lines)


def self_test() -> str:
    """Vérifie réellement l'isolation (réseau, dossier personnel, écriture)."""
    ok, msg = sandbox_available()
    if not ok:
        return f"❌ {msg}"
    code = (
        "import os, socket\n"
        "r = {}\n"
        "r['ecriture /work'] = os.access('/work', os.W_OK)\n"
        f"r['home_visible'] = os.path.exists({str(_cfg['home'] / '.ssh')!r}) or os.path.exists({str(_cfg['home'] / '.groq_config')!r})\n"
        "try:\n"
        "    socket.create_connection(('1.1.1.1', 53), 2); r['reseau'] = 'OUVERT'\n"
        "except Exception:\n"
        "    r['reseau'] = 'bloque'\n"
        "print(r)\n"
    )
    out = run_in_sandbox(code=code, name="selftest")
    try:
        (sandbox_dir() / "selftest.py").unlink()        # script de test : ne rien laisser derrière
    except OSError:
        pass
    good = "'reseau': 'bloque'" in out and "'home_visible': False" in out and "'ecriture /work': True" in out
    return ("✅ Isolation vérifiée (réseau bloqué, dossier personnel invisible, écriture limitée à /work)."
            if good else "❌ Isolation NON conforme ou bwrap inutilisable :\n" + out)


# ── Point d'entrée de l'outil « python » ─────────────────────────────────────
def tool_python(code=None, name=None, args=None) -> str:
    """Aiguillage : code fourni → bac à sable ; sinon nom approuvé → hors bac à sable ; sinon script du bac à sable."""
    if isinstance(args, str):
        args = args.split()
    if code is None and name and is_approved(name):
        return run_approved(name, args)
    if code is not None and name and is_approved(name):
        return (f"❌ « {name} » est un script approuvé : pour le modifier, utiliser un autre nom "
                f"(le code approuvé ne se remplace pas à la volée).")
    return run_in_sandbox(code=code, name=name, args=args)


if __name__ == "__main__":
    base = Path(os.environ.get("SB_BASE", "./.sbtest"))
    configure(base, base / "workspace")
    print(list_text())
    print(self_test())
