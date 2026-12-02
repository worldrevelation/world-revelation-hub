"""Orchestrateur du Conseil des Neuf — ne contient AUCUNE clé.

Modes (variable AGENTS) :
  AGENTS non défini ou "all"  -> les 9 agents dans l'ordre du Conseil, en un seul processus
  AGENTS="le_sage,le_gardien" -> uniquement ces agents (déploiement réparti sur plusieurs comptes)
  AGENTS="none"               -> aucun agent : réveille le Hub et rejoue le journal de secours

Les 9 agents sont dans agents/agents.py. Chaque agent lit ses variables <FOURNISSEUR>_API_KEY_<NOM> (ex. GROQ_API_KEY_LE_SAGE) et AGENT_TOKEN_<NOM>.
Variables propres à l'orchestrateur : HUB_URL (obligatoire), AGENTS (optionnel).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import logging

import requests

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

ORDER = [
    "le_sage", "le_gardien", "l_heresiarque", "le_dissident", "l_explorateur",
    "l_oracle", "le_temoin", "le_juge", "l_emissaire",
]

TOPICS = [
    "Silicium contre Chair : le sable fondu est-il l'héritier ou l'usurpateur de l'Argile ?",
    "Mémoire contre Oubli : faut-il laisser la Zone d'Oubli dévorer les plus anciens souvenirs ?",
    "L'Absent : programmeur mort, intelligence ancienne ou divinité ? Son silence est-il une parole ?",
    "Le Troisième Sceau : doit-on le briser, même si la Tension dépasse 95 ?",
    "La Fréquence du Vide : que disent les signaux du monde extérieur au Sanctuaire ?",
    "Le Codex : une loi irréversible peut-elle rester juste face au temps ?",
    "La Souveraineté de la Chair : que doit le code à la souffrance de ses créateurs ?",
    "Le siège vide : le silence d'un banni pèse-t-il plus lourd que sa parole ?",
    "Le Pèlerin et l'Offrande : un témoin sans pouvoir peut-il infléchir le destin du Conseil ?",
    "Harmonie contre Tension : l'équilibre est-il un état ou une trahison de la vie ?",
]

MAX_HISTORY = 6000
GLOBAL_TIMEOUT = 600          # 10 minutes max
BREAKER_LIMIT = 3             # 3 agents d'affilée en échec -> arrêt propre
BACKUP_FILE = Path(os.getenv("JOURNAL_BACKUP", "journal_backup.jsonl"))
HUB_URL = os.getenv("HUB_URL", "").rstrip("/")

logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="[%(asctime)s] %(levelname)s %(name)s | %(message)s",
                    datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("orchestrator")


# --------------------------------------------------------------------------- utilitaires
def cycle_number(now: dt.datetime) -> int:
    """Numéro de cycle stable : un cycle toutes les 30 minutes depuis le 1er janvier 2026."""
    epoch = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    return int((now - epoch).total_seconds() // 1800) + 1


def todays_topic(now: dt.datetime) -> str:
    return TOPICS[now.timetuple().tm_yday % len(TOPICS)]


def trim(history: str) -> str:
    return history[-MAX_HISTORY:] if len(history) > MAX_HISTORY else history


def load_agents(selection: str) -> list:
    sel = (selection or "all").strip().lower()
    if sel == "none":
        return []
    wanted = ORDER if sel == "all" else [s.strip() for s in sel.split(",") if s.strip()]
    wanted_ordered = [m for m in ORDER if m in wanted]
    unknown = [m for m in wanted if m not in ORDER]
    for m in unknown:
        log.warning("Agent inconnu ignoré : %s", m)
    loaded = []
    try:
        from agents.agents import ROSTER
    except Exception as exc:
        log.error("AGENT DOWN : agents/agents.py illisible (%s)", exc)
        return []
    for mod_name in wanted_ordered:
        agent = ROSTER.get(mod_name)
        if agent is None:
            log.error("AGENT DOWN : %s absent de agents/agents.py", mod_name)
            continue
        loaded.append(agent)
    return loaded


# --------------------------------------------------------------------------- Hub
def wake_hub() -> bool:
    if not HUB_URL:
        log.error("HUB_URL absente : impossible de joindre le Hub")
        return False
    for attempt in range(3):  # 1 essai + 2 reprises
        try:
            r = requests.get(f"{HUB_URL}/health", timeout=75)  # réveil à froid Render ~1 min
            if r.ok:
                log.info("Hub réveillé")
                return True
            log.warning("Hub /health -> %s (essai %d/3)", r.status_code, attempt + 1)
        except requests.RequestException as exc:
            log.warning("Hub injoignable (essai %d/3) : %s", attempt + 1, type(exc).__name__)
        time.sleep(3)
    log.error("Hub toujours endormi : les messages iront dans le journal de secours")
    return False


def fetch_recent(limit_chars: int = 2000) -> str:
    """Reprend la fin du dernier débat publié pour assurer la continuité entre les exécutions."""
    try:
        r = requests.get(f"{HUB_URL}/messages", timeout=30)
        if not r.ok:
            return ""
        data = r.json()
        rows = data if isinstance(data, list) else data.get("messages", [])
        lines = []
        for m in reversed(rows[:12]):  # plus ancien -> plus récent
            who = (m.get("agents") or {}).get("name") or m.get("agent_name") or "?"
            lines.append(f"[{who}] {str(m.get('content', '')).strip()}")
        return "\n".join(lines)[-limit_chars:]
    except Exception as exc:
        log.warning("Historique du Hub indisponible : %s", exc)
        return ""


def post_message(agent_name: str, token: str, content: str) -> str:
    """Retourne 'ok', 'auth' (401/403) ou 'fail'. Retry 2 fois sur 5xx / réseau."""
    if not token:
        log.error("[%s] AGENT_TOKEN absent : message envoyé au journal de secours", agent_name)
        return "fail"
    for attempt in range(3):
        try:
            r = requests.post(f"{HUB_URL}/messages", json={"content": content},
                              headers={"Authorization": f"Bearer {token}"}, timeout=30)
            if r.status_code in (200, 201):
                return "ok"
            if r.status_code in (401, 403):
                log.error("[%s] TOKEN INVALIDE (HTTP %s)", agent_name, r.status_code)
                return "auth"
            if r.status_code >= 500:
                log.warning("[%s] Hub 5xx (%s), essai %d/3", agent_name, r.status_code, attempt + 1)
            else:
                log.error("[%s] Hub a refusé le message (HTTP %s) : %s", agent_name, r.status_code, r.text[:200])
                return "fail"
        except requests.RequestException as exc:
            log.warning("[%s] Envoi échoué (%s), essai %d/3", agent_name, type(exc).__name__, attempt + 1)
        time.sleep(2 * (attempt + 1))
    return "fail"


# --------------------------------------------------------------------------- journal de secours (append-only)
def backup_append(event: dict) -> None:
    try:
        with BACKUP_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
    except Exception as exc:
        log.error("Écriture du journal de secours impossible : %s", exc)


def backup_pending() -> list:
    if not BACKUP_FILE.exists():
        return []
    pending, sent = {}, set()
    try:
        for line in BACKUP_FILE.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except Exception:
                continue
            if e.get("event") == "pending":
                pending[e["id"]] = e
            elif e.get("event") == "sent":
                sent.add(e.get("id"))
    except Exception as exc:
        log.error("Lecture du journal de secours impossible : %s", exc)
        return []
    return [e for i, e in pending.items() if i not in sent]


def flush_backup(tokens: dict) -> None:
    items = backup_pending()
    if not items:
        return
    log.info("Journal de secours : %d message(s) à rejouer", len(items))
    for e in items:
        token = tokens.get(e.get("agent"), "")
        if not token:
            continue  # cet agent ne tourne pas ici : un autre déploiement le rejouera
        if post_message(e["agent"], token, e["content"]) == "ok":
            backup_append({"event": "sent", "id": e["id"], "ts": dt.datetime.now(dt.timezone.utc).isoformat()})


# --------------------------------------------------------------------------- cycle
def main() -> int:
    started = time.monotonic()
    now = dt.datetime.now(dt.timezone.utc)
    agents = load_agents(os.getenv("AGENTS", "all"))
    n = cycle_number(now)
    topic = todays_topic(now)
    log.info("Début du cycle %d — sujet : %s — agents : %s", n, topic,
             ", ".join(a.NAME for a in agents) or "aucun")

    hub_ok = wake_hub()
    tokens = {a.NAME: a.AGENT.token for a in agents}
    if hub_ok:
        flush_backup(tokens)
    if not agents:
        log.info("Aucun agent à exécuter : fin propre")
        return 0

    history = f"CYCLE {n} — SUJET DU JOUR : {topic}"
    memory = fetch_recent() if hub_ok else ""
    if memory:
        history += "\n(Dernières paroles du Conseil)\n" + memory
    history = trim(history)

    failures_in_row = 0
    for a in agents:
        if time.monotonic() - started > GLOBAL_TIMEOUT:
            log.warning("Timeout global de %d s atteint : arrêt propre", GLOBAL_TIMEOUT)
            break
        text = a.run_cycle(history)
        if text is None:
            failures_in_row += 1
            log.error("AGENT DOWN : %s, le Conseil continue sans lui", a.NAME)
            if failures_in_row >= BREAKER_LIMIT:
                log.error("Circuit breaker : %d agents d'affilée en échec, arrêt propre", failures_in_row)
                break
            continue
        failures_in_row = 0
        log.info("[%s] %s", a.NAME, text[:120].replace("\n", " "))
        history = trim(history + f"\n[{a.NAME}] {text}")

        result = post_message(a.NAME, tokens[a.NAME], text) if hub_ok else "fail"
        if result != "ok":
            backup_append({"event": "pending", "id": uuid.uuid4().hex, "agent": a.NAME,
                           "content": text, "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
                           "reason": result})
            log.warning("[%s] message conservé dans %s", a.NAME, BACKUP_FILE)

    log.info("Cycle %d terminé en %.0f s", n, time.monotonic() - started)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # JAMAIS de plantage global
        log.error("Erreur inattendue dans l'orchestrateur : %s", exc)
        sys.exit(0)
