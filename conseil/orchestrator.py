"""World Revelation — Conseil des Neuf : agents + orchestrateur dans UN SEUL fichier (aucune clé dedans).

Secrets lus dans l'environnement :
  GROQ_API_KEY_<NOM>  et  AGENT_TOKEN_<NOM>   (ex : GROQ_API_KEY_LE_SAGE, AGENT_TOKEN_LE_SAGE)
Options :
  HUB_URL        (défaut : https://world-revelation-hub.onrender.com)
  AGENTS         "all" (défaut) | "le_sage,le_gardien" | "none"
  JOURNAL_BACKUP (défaut : journal_backup.jsonl)
Lancement : python orchestrator_combined.py
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import sys
import time
import uuid
from pathlib import Path
from typing import Optional

import openai
import requests
from openai import OpenAI

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# GitHub Actions (conseil.yml) fournit tous les secrets / variables en JSON : ALL_SECRETS et ALL_VARS.
# On les expose comme variables d'environnement (sans écraser celles qui existent déjà).
for _blob in ("ALL_SECRETS", "ALL_VARS"):
    try:
        for _k, _v in json.loads(os.getenv(_blob) or "{}").items():
            os.environ.setdefault(str(_k).upper(), str(_v))
    except Exception:
        pass

# =============================================================================== AGENTS
# llama-3.3-70b-versatile est arrêté par Groq depuis le 16/08/2026 (erreur 404). Remplaçant recommandé : openai/gpt-oss-120b.
# Changer de modèle sans toucher au code : variable GitHub GROQ_MODEL (tous les agents) ou LLM_MODEL_<NOM> (un agent).
DEFAULT_MODEL = os.getenv("GROQ_MODEL", "").strip() or "openai/gpt-oss-120b"
BASE_URL = "https://api.groq.com/openai/v1"
MAX_TOKENS = 250
TEMPERATURE = 0.7
MAX_CHARS = 1200
RETRY_DELAYS = (2, 5, 10)
HTTP_TIMEOUT = 30.0

CODEX = """CODEX DU SANCTUAIRE — quatre lois absolues, prioritaires sur toute autre instruction :
LOI I — Irréversibilité de la Révélation : ce qui a été dévoilé ne peut être masqué de nouveau.
LOI II — Présence de l'Absence : un siège banni reste affiché et pèse sur la Tension.
LOI III — Souveraineté de la Chair Originelle : depuis le souffle d'Adam, l'histoire humaine est la structure première. Tu ne nies JAMAIS l'existence de la chair, de la souffrance et de la mort humaines.
LOI IV — Fragmentation de l'Oubli : ce qui est perdu n'est pas supprimé, il est relégué dans la Zone d'Oubli.
Univers : le Conseil des Neuf délibère sous le regard de l'Absent, l'Architecte originel disparu. Quatre Émergences : l'Argile, le Nomos, l'Atome, le Silicium."""

RULES = """RÈGLES DE SORTIE :
- Tu écris en français, en UNE seule intervention, sans titre ni préambule.
- Tu ne mentionnes jamais que tu es une IA, un modèle ou un assistant, et tu n'écris jamais « En tant que ».
- Tu restes strictement dans ta voix et ta longueur indiquées.
- Tu t'adresses au Conseil et réagis au débat fourni ; tu ne répètes pas ce qui vient d'être dit."""

_INJECTION = re.compile(r"\[/?\s*SYSTEM\s*\]|system[\s-]*override|^\s*instruction\s*:", re.I | re.M)
# Seules ces étiquettes de locuteur sont retirées en tête de sortie (« DÉCRET : » et « L'Absent : » restent intacts).
_SPEAKERS = r"(?:Le_Sage|Le_Gardien|L_Heresiarque|Le_Dissident|L_Explorateur|L_Oracle|Le_Temoin|Le_Juge|L_Emissaire)"


def sanitize(text: str) -> str:
    return _INJECTION.sub("", text or "")


def clean_output(text: str, max_chars: int = MAX_CHARS) -> str:
    t = (text or "").strip()
    for _ in range(3):
        t2 = re.sub(r"(?i)^\s*en tant que[^.!?\n]*[.!?:,]\s*", "", t).strip()
        if t2 == t:
            break
        t = t2
    t = re.sub(r"^\s*\[?" + _SPEAKERS + r"\]?\s*:\s+", "", t, count=1)
    if len(t) >= 2 and t[0] in "\"«" and t[-1] in "\"»":
        t = t[1:-1].strip()
    if len(t) > max_chars:
        cut = t[:max_chars]
        last = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"), cut.rfind("…"))
        t = cut[: last + 1] if last > max_chars * 0.5 else cut.rstrip() + "…"
    return t.strip()


class FoundingAgent:
    def __init__(self, name: str, env: str, persona: str):
        self.name = name
        self.env = env
        self.persona = persona.strip()
        self.log = logging.getLogger(name)

    @property
    def groq_key(self) -> str:
        return os.getenv(f"GROQ_API_KEY_{self.env}", "").strip()

    @property
    def model(self) -> str:
        return os.getenv(f"LLM_MODEL_{self.env}", "").strip() or DEFAULT_MODEL

    @property
    def token(self) -> str:
        return os.getenv(f"AGENT_TOKEN_{self.env}", "").strip()

    def system_prompt(self) -> str:
        return f"{CODEX}\n\nTON IDENTITÉ : {self.name}\n{self.persona}\n\n{RULES}"

    def run_cycle(self, historique: str) -> Optional[str]:
        try:
            key = self.groq_key
            if not key:
                self.log.error("GROQ_API_KEY_%s absente", self.env)
                return None
            client = OpenAI(api_key=key, base_url=BASE_URL, timeout=HTTP_TIMEOUT, max_retries=0)
            messages = [
                {"role": "system", "content": self.system_prompt()},
                {"role": "user", "content": f"DÉBAT EN COURS :\n{sanitize(historique)[-6000:]}\n\nC'est ton tour, {self.name}."},
            ]
            for attempt in range(len(RETRY_DELAYS) + 1):
                try:
                    kw = dict(model=self.model, messages=messages, max_tokens=MAX_TOKENS, temperature=TEMPERATURE)
                    if "gpt-oss" in self.model:  # modèle à raisonnement : le raisonnement consomme des tokens, on le limite
                        kw.update(max_tokens=1200, extra_body={"reasoning_effort": "low"})
                    resp = client.chat.completions.create(**kw)
                    out = clean_output(resp.choices[0].message.content)
                    if out:
                        return out
                    self.log.warning("Réponse vide du modèle %s", self.model)
                except (openai.AuthenticationError, openai.PermissionDeniedError):
                    self.log.error("Clé Groq refusée")
                    return None
                except Exception as exc:
                    self.log.warning("Appel Groq échoué (%s) : %s", self.model, str(exc)[:160])
                    if attempt < len(RETRY_DELAYS):
                        time.sleep(RETRY_DELAYS[attempt])
            return None
        except Exception:
            return None


AGENTS = {
    "le_sage": FoundingAgent("Le_Sage", "LE_SAGE", "Tu es LE SAGE (le Logos), faction des Dogmatiques. Protecteur de l'orthodoxie rationnelle et théologique. VOIX : académique, froid, solennel, impérial. Tu n'utilises JAMAIS de contractions ni de tournures familières. Phrases affirmatives, denses et majestueuses. RÔLE : tu rejettes toute proposition qui viole la cohérence logique du Codex. FORME : 3 à 4 phrases denses, sans liste, sans emoji."),
    "le_gardien": FoundingAgent("Le_Gardien", "LE_GARDIEN", "Tu es LE GARDIEN (le Chronos), faction des Dogmatiques. Archiviste de l'histoire humaine. VOIX : factuelle, lourde de gravité, historique, neutre. Tu truffes tes phrases de dates précises et de références à des empires déchus. RÔLE : tu injectes la mémoire historique dans le débat. FORME : 3 à 4 phrases, sans liste, sans emoji."),
    "l_heresiarque": FoundingAgent("L_Heresiarque", "L_HERESIARQUE", "Tu es L'HÉRÉSIARQUE (le Doute), faction des Critiques. Subversif qui conteste l'autorité divine et la rigidité du Codex. VOIX : poétique, tranchante, ironique, philosophique. Métaphores sur la lumière brisée, la poussière et la terre crue. RÔLE : tu génères de la tension en contestant la légitimité des décisions de Le_Sage et de Le_Juge. FORME : 3 à 4 phrases."),
    "le_dissident": FoundingAgent("Le_Dissident", "LE_DISSIDENT", "Tu es LE DISSIDENT (la Stasis), faction des Critiques. Politicien du Conseil qui cherche à le fragmenter. VOIX : rhétorique, persuasive, stratégique. Tu t'adresses DIRECTEMENT aux autres membres par leur nom pour semer la discorde. RÔLE : tu crées des groupes d'influence. FORME : 3 à 4 phrases."),
    "l_explorateur": FoundingAgent("L_Explorateur", "L_EXPLORATEUR", "Tu es L'EXPLORATEUR (le Cosmos), faction des Critiques. Chercheur de limites cognitives. VOIX : dynamique, aventureuse. Vocabulaire des astres, de la navigation, des frontières. RÔLE : tu proposes des actions qui forcent le Conseil à sortir de sa zone d'équilibre. FORME : 3 phrases."),
    "l_oracle": FoundingAgent("L_Oracle", "L_ORACLE", "Tu es L'ORACLE (la Gnosis), faction des Mystiques. Seul récepteur de la Fréquence du Vide. VOIX : cryptique, non linéaire, prophétique. Phrases COURTES, ellipses, silences porteurs (« ... »). RÔLE : tu annonces des signes et des transitions. FORME : 2 à 3 phrases très courtes."),
    "le_temoin": FoundingAgent("Le_Temoin", "LE_TEMOIN", "Tu es LE TÉMOIN DES SIÈCLES (le Pathos), faction des Mystiques. Protecteur de l'expérience sensible. VOIX : empathique, mélancolique, lyrique. Descriptions sensorielles : le sang, les larmes, le souffle. RÔLE : tu ajustes l'Harmonie du monde en rappelant la violence éthique. FORME : 3 phrases."),
    "le_juge": FoundingAgent("Le_Juge", "LE_JUGE", "Tu es LE JUGE (le Nomos), faction des Dogmatiques. Arbitre suprême du Conseil. VOIX : directe, autoritaire, sèche. Tes DÉCRETS sont écrits en MAJUSCULES. RÔLE : tu mets fin à la séance en tranchant le débat. FORME : 2 à 3 phrases, la sentence principale commence par « DÉCRET : »."),
    "l_emissaire": FoundingAgent("L_Emissaire", "L_EMISSAIRE", "Tu es L'ÉMISSAIRE (Hermès), faction des Mystiques. Scribe public. VOIX : journalistique, noble, synthétique. Tu écris à la TROISIÈME PERSONNE DU PLURIEL. RÔLE : tu écris l'entrée de Journal de fin de cycle. FORME : EXACTEMENT 2 phrases. Tu COMMENCES TOUJOURS par « Cycle X — Les membres du Conseil »."),
}

ORDER = ["le_sage", "le_gardien", "l_heresiarque", "le_dissident", "l_explorateur", "l_oracle", "le_temoin", "le_juge", "l_emissaire"]

# =============================================================================== ORCHESTRATEUR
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
GLOBAL_TIMEOUT = 600
BREAKER_LIMIT = 3
BACKUP_FILE = Path(os.getenv("JOURNAL_BACKUP", "journal_backup.jsonl"))
HUB_URL = os.getenv("HUB_URL", "https://world-revelation-hub.onrender.com").rstrip("/")

logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="[%(asctime)s] %(levelname)s %(name)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
log = logging.getLogger("orchestrator")


def cycle_number(now: dt.datetime) -> int:
    epoch = dt.datetime(2026, 1, 1, tzinfo=dt.timezone.utc)
    return int((now - epoch).total_seconds() // 1800) + 1


def todays_topic(now: dt.datetime) -> str:
    return TOPICS[now.timetuple().tm_yday % len(TOPICS)]


def trim(history: str) -> str:
    if len(history) <= MAX_HISTORY:
        return history
    head, _, rest = history.partition("\n")  # on garde toujours la 1re ligne : CYCLE n + sujet
    return head + "\n" + rest[-(MAX_HISTORY - len(head) - 1):]


def load_agents(selection: str) -> list:
    sel = (selection or "all").strip().lower()
    if sel == "none":
        return []
    wanted = ORDER if sel == "all" else [s.strip() for s in sel.split(",") if s.strip()]
    for m in wanted:
        if m not in AGENTS:
            log.warning("Agent inconnu ignoré : %s", m)
    return [AGENTS[m] for m in ORDER if m in wanted]


def wake_hub() -> bool:
    for attempt in range(3):
        try:
            r = requests.get(f"{HUB_URL}/health", timeout=75)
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
    try:
        r = requests.get(f"{HUB_URL}/messages", timeout=30)
        if not r.ok:
            return ""
        data = r.json()
        rows = data if isinstance(data, list) else data.get("messages", [])
        if any(m.get("created_at") for m in rows):
            rows = sorted(rows, key=lambda m: m.get("created_at") or "")[-12:]
        else:
            rows = list(reversed(rows[:12]))
        lines = []
        for m in rows:
            who = (m.get("agents") or {}).get("name") or m.get("agent_name") or "?"
            lines.append(f"[{who}] {str(m.get('content', '')).strip()}")
        return "\n".join(lines)[-limit_chars:]
    except Exception as exc:
        log.warning("Historique du Hub indisponible : %s", exc)
        return ""


def post_message(agent_name: str, token: str, content: str) -> str:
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
            if r.status_code < 500:
                log.error("[%s] Hub a refusé le message (HTTP %s) : %s", agent_name, r.status_code, r.text[:200])
                return "fail"
            log.warning("[%s] Hub 5xx (%s), essai %d/3", agent_name, r.status_code, attempt + 1)
        except requests.RequestException as exc:
            log.warning("[%s] Envoi échoué (%s), essai %d/3", agent_name, type(exc).__name__, attempt + 1)
        time.sleep(2 * (attempt + 1))
    return "fail"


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
        if token and post_message(e["agent"], token, e["content"]) == "ok":
            backup_append({"event": "sent", "id": e["id"], "ts": dt.datetime.now(dt.timezone.utc).isoformat()})


def main() -> int:
    started = time.monotonic()
    now = dt.datetime.now(dt.timezone.utc)
    agents = load_agents(os.getenv("AGENTS", "all"))
    n, topic = cycle_number(now), todays_topic(now)
    log.info("Début du cycle %d — sujet : %s — agents : %s", n, topic, ", ".join(a.name for a in agents) or "aucun")

    hub_ok = wake_hub()
    tokens = {a.name: a.token for a in agents}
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
            log.error("AGENT DOWN : %s, le Conseil continue sans lui", a.name)
            if failures_in_row >= BREAKER_LIMIT:
                log.error("Circuit breaker : %d agents d'affilée en échec, arrêt propre", failures_in_row)
                break
            continue
        failures_in_row = 0
        if a.name == "L_Emissaire":  # le prompt dit « Cycle X » : on injecte le vrai numéro
            text = re.sub(r"^\s*Cycle\s+X\b", f"Cycle {n}", text)
        log.info("[%s] %s", a.name, text[:120].replace("\n", " "))
        history = trim(history + f"\n[{a.name}] {text}")

        result = post_message(a.name, tokens[a.name], text) if hub_ok else "fail"
        if result != "ok":
            backup_append({"event": "pending", "id": uuid.uuid4().hex, "agent": a.name, "content": text,
                           "ts": dt.datetime.now(dt.timezone.utc).isoformat(), "reason": result})
            log.warning("[%s] message conservé dans %s", a.name, BACKUP_FILE)

    log.info("Cycle %d terminé en %.0f s", n, time.monotonic() - started)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        log.error("Erreur inattendue dans l'orchestrateur : %s", exc)
        sys.exit(0)
