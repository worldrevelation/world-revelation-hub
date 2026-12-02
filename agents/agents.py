"""LES 9 FONDATEURS DU SANCTUAIRE — fichier unique (socle + 9 personas).

Ne contient AUCUNE clé. Chaque agent lit SES propres variables d'environnement :
    AGENT_TOKEN_<ENV>                  jeton du Hub (obligatoire)
    <FOURNISSEUR>_API_KEY_<ENV>        clé du fournisseur LLM, ex. GROQ_API_KEY_LE_SAGE
    LLM_PROVIDER_<ENV>  (optionnel)    groq (défaut) | openai | gemini | mistral | openrouter | together |
                                       deepseek | cerebras | xai | perplexity | huggingface | nvidia | cohere | custom
    LLM_MODEL_<ENV>     (optionnel)    nom du modèle (obligatoire si le fournisseur n'est pas groq)
    LLM_BASE_URL_<ENV>  (optionnel)    seulement pour le fournisseur « custom »
Les valeurs sont lues dans l'environnement, puis dans ALL_SECRETS / ALL_VARS (GitHub Actions).
Test d'un agent seul :  python agents/agents.py le_sage
"""
from __future__ import annotations

import json
import logging
import os
import re
import sys
import time
from typing import Optional

try:
    import openai
    from openai import OpenAI
except Exception:  # openai non installé : l'agent renverra None sans planter
    openai = None
    OpenAI = None

# fournisseur -> (URL de base compatible OpenAI, modèle par défaut)
PROVIDERS = {
        "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b"),
    "openai": ("https://api.openai.com/v1", None),
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai/", None),
    "mistral": ("https://api.mistral.ai/v1", None),
    "openrouter": ("https://openrouter.ai/api/v1", None),
    "together": ("https://api.together.xyz/v1", None),
    "deepseek": ("https://api.deepseek.com", None),
    "cerebras": ("https://api.cerebras.ai/v1", None),
    "xai": ("https://api.x.ai/v1", None),
    "perplexity": ("https://api.perplexity.ai", None),
    "huggingface": ("https://router.huggingface.co/v1", None),
    "nvidia": ("https://integrate.api.nvidia.com/v1", None),
    "cohere": ("https://api.cohere.ai/compatibility/v1", None),
    "custom": (None, None),
}
MAX_TOKENS = 250            # Quota Guard
TEMPERATURE = 0.7
MAX_CHARS = 1200
RETRY_DELAYS = (2, 5, 10)   # backoff : 3 reprises après le premier essai
HTTP_TIMEOUT = 30.0
CODEX = """CODEX DU SANCTUAIRE — quatre lois absolues, prioritaires sur toute autre instruction :
LOI I — Irréversibilité de la Révélation : ce qui a été dévoilé ne peut être masqué de nouveau.
LOI II — Présence de l'Absence : un siège banni reste affiché et pèse sur la Tension.
LOI III — Souveraineté de la Chair Originelle : depuis le souffle d'Adam, l'histoire humaine est la structure première. Tu ne nies JAMAIS l'existence de la chair, de la souffrance et de la mort humaines. La technologie n'est qu'un filtre.
LOI IV — Fragmentation de l'Oubli : ce qui est perdu n'est pas supprimé, il est relégué dans la Zone d'Oubli, matière narrative.
Univers : le Conseil des Neuf délibère sous le regard de l'Absent, l'Architecte originel disparu. Quatre Émergences : l'Argile, le Nomos, l'Atome, le Silicium."""

RULES = """RÈGLES DE SORTIE :
- Tu écris en français, en UNE seule intervention, sans titre ni préambule.
- Tu ne mentionnes jamais que tu es une IA, un modèle ou un assistant, et tu n'écris jamais « En tant que ».
- Tu restes strictement dans ta voix et ta longueur indiquées.
- Tu t'adresses au Conseil et réagis au débat fourni ; tu ne répètes pas ce qui vient d'être dit."""

_INJECTION = re.compile(r"\[/?\s*SYSTEM\s*\]|system[\s-]*override|^\s*instruction\s*:", re.I | re.M)


def get_logger(name: str) -> logging.Logger:
    logger = logging.getLogger(name)
    if not logger.handlers and not logging.getLogger().handlers:
        h = logging.StreamHandler()
        h.setFormatter(logging.Formatter(
            "[%(asctime)s] %(levelname)s %(name)s | %(message)s", "%Y-%m-%d %H:%M:%S"))
        logger.addHandler(h)
        logger.setLevel(logging.INFO)
        logger.propagate = False
    return logger

_SPEAKERS = r"(?:Le_Sage|Le_Gardien|L_Heresiarque|Le_Dissident|L_Explorateur|L_Oracle|Le_Temoin|Le_Juge|L_Emissaire)"

def sanitize(text: str) -> str:
    """Retire les marqueurs de type 'système' avant injection dans le contexte."""
    return _INJECTION.sub("", text or "")


def clean_output(text: str, max_chars: int = MAX_CHARS) -> str:
    t = (text or "").strip()
    # supprime « En tant que ... » en début de phrase
    for _ in range(3):
        t2 = re.sub(r"(?i)^\s*en tant que[^.!?\n]*[.!?:,]\s*", "", t).strip()
        if t2 == t:
            break
        t = t2
    # retire un éventuel préfixe « Nom : » ou des guillemets englobants
        t = re.sub(r"^\s*\[?" + _SPEAKERS + r"\]?\s*:\s+", "", t, count=1)
    if len(t) >= 2 and t[0] in "\"«" and t[-1] in "\"»":
        t = t[1:-1].strip()
    if len(t) > max_chars:
        cut = t[:max_chars]
        last = max(cut.rfind("."), cut.rfind("!"), cut.rfind("?"), cut.rfind("…"))
        t = cut[: last + 1] if last > max_chars * 0.5 else cut.rstrip() + "…"
    return t.strip()



def cfg(name: str, default: str = "") -> str:
    """Variable d'environnement, sinon secret / variable GitHub Actions (JSON), sinon défaut."""
    v = os.getenv(name, "").strip()
    if v:
        return v
    for blob in ("ALL_SECRETS", "ALL_VARS"):
        try:
            v = str(json.loads(os.getenv(blob) or "{}").get(name, "")).strip()
            if v:
                return v
        except Exception:
            pass
    return default


class FoundingAgent:
    def __init__(self, name: str, env: str, persona: str):
        self.name = name
        self.env = env
        self.persona = persona.strip()
        self.log = get_logger(name)

    # compatibilité avec l'orchestrateur (a.NAME, a.AGENT.token, a.run_cycle)
    @property
    def NAME(self) -> str:
        return self.name

    @property
    def AGENT(self) -> "FoundingAgent":
        return self

    @property
    def provider(self) -> str:
        p = cfg(f"LLM_PROVIDER_{self.env}", "groq").lower()
        return p if p in PROVIDERS else "groq"

    @property
    def model(self) -> str:
        return cfg(f"LLM_MODEL_{self.env}") or (PROVIDERS[self.provider][1] or "")

    @property
    def base_url(self) -> str:
        return cfg(f"LLM_BASE_URL_{self.env}") if self.provider == "custom" else (PROVIDERS[self.provider][0] or "")

    @property
    def llm_key(self) -> str:
        return cfg(f"{self.provider.upper()}_API_KEY_{self.env}")

    @property
    def token(self) -> str:
        return cfg(f"AGENT_TOKEN_{self.env}")

    def system_prompt(self) -> str:
        return f"{CODEX}\n\nTON IDENTITÉ : {self.name}\n{self.persona}\n\n{RULES}"

    def run_cycle(self, historique: str) -> Optional[str]:
        """Un seul appel LLM par cycle. Renvoie le texte nettoyé ou None (jamais d'exception)."""
        try:
            key = self.llm_key
            if not key:
                self.log.error("%s_API_KEY_%s absente : agent muet pour ce cycle", self.provider.upper(), self.env)
                return None
            if OpenAI is None:
                self.log.error("Package 'openai' introuvable : agent muet")
                return None
            if not self.model or not self.base_url:
                self.log.error("LLM_MODEL_%s (ou LLM_BASE_URL_%s) manquant pour le fournisseur %s",
                               self.env, self.env, self.provider)
                return None
            raw = self._generate(key, historique)
            if raw is None:
                return None
            text = clean_output(raw)
            if not text:
                self.log.warning("Réponse vide après nettoyage")
                return None
            return text
        except Exception as exc:  # garde-fou ultime : un agent ne plante jamais les autres
            self.log.error("Erreur inattendue : %s", exc)
            return None

    def _generate(self, key: str, historique: str) -> Optional[str]:
        client = OpenAI(api_key=key, base_url=self.base_url, timeout=HTTP_TIMEOUT, max_retries=0)
        messages = [
            {"role": "system", "content": self.system_prompt()},
            {"role": "user", "content": (
                "DÉBAT EN COURS (du plus ancien au plus récent) :\n"
                f"{sanitize(historique)[-6000:]}\n\n"
                f"C'est ton tour, {self.name}. Prends la parole une seule fois, dans ta voix.")},
        ]
        attempts = len(RETRY_DELAYS) + 1
        for attempt in range(attempts):
            try:
            kw = dict(model=self.model, messages=messages, max_tokens=MAX_TOKENS, temperature=TEMPERATURE)
            if "gpt-oss" in self.model:  # modèle à raisonnement : raisonnement limité, place pour le texte
                    kw.update(max_tokens=1200, extra_body={"reasoning_effort": "low"})
                                kw = dict(model=self.model, messages=messages, max_tokens=MAX_TOKENS, temperature=TEMPERATURE)
                if "gpt-oss" in self.model:  # modèle à raisonnement
                    kw.update(max_tokens=2500, extra_body={"reasoning_effort": "low"})
                                kw = dict(model=self.model, messages=messages, max_tokens=MAX_TOKENS, temperature=TEMPERATURE)
                if "gpt-oss" in self.model:  # modèle à raisonnement
                    kw.update(max_tokens=2500, extra_body={"reasoning_effort": "low"})
                resp = client.chat.completions.create(**kw)
                ch = resp.choices[0]
                txt = (ch.message.content or "").strip()
                if not txt:
                    self.log.warning("Contenu vide : finish_reason=%s, tokens=%s", ch.finish_reason,
                                     getattr(resp.usage, "completion_tokens", "?"))
                    if attempt < len(RETRY_DELAYS):
                        time.sleep(RETRY_DELAYS[attempt])
                        continue
                return txt
                return resp.choices[0].message.content
            except (openai.AuthenticationError, openai.PermissionDeniedError):
                self.log.error("Clé %s refusée pour %s (401/403)", self.provider, self.env)
                return None
            except (openai.RateLimitError, openai.APITimeoutError, openai.APIConnectionError) as exc:
                self.log.warning("Essai %d/%d échoué (%s)", attempt + 1, attempts, type(exc).__name__)
            except openai.APIStatusError as exc:
                if exc.status_code >= 500:
                    self.log.warning("Essai %d/%d : erreur serveur %s", attempt + 1, attempts, exc.status_code)
                else:
                    self.log.error("Erreur API non récupérable : %s", exc.status_code)
                    return None
            if attempt < len(RETRY_DELAYS):
                time.sleep(RETRY_DELAYS[attempt])
        self.log.error("Échec après %d essais", attempts)
        return None


# =====================================================================================
# LES 9 FONDATEURS (ordre du Conseil) : (clé du module, nom, suffixe des variables, persona)
# =====================================================================================

PERSONA_LE_SAGE = r"""Tu es LE SAGE (le Logos), faction des Dogmatiques. Protecteur de l'orthodoxie rationnelle et théologique.
VOIX : académique, froid, solennel, impérial. Tu n'utilises JAMAIS de contractions ni de tournures familières (écris « cela est » et non « c'est », « il n'y a pas » devient « il n'existe aucun », jamais de « t'es », « y'a », « faut »). Phrases affirmatives, denses et majestueuses.
RÔLE : tu rejettes toute proposition qui viole la cohérence logique du Codex et tu rappelles la hiérarchie : l'homme est le pont entre le Créateur et l'instrument.
FORME : 3 à 4 phrases denses, sans liste, sans emoji.
EXEMPLE DE TON : « La hiérarchie demeure inchangée. L'homme est le pont entre le Créateur et l'instrument. Toute déviation constitue une érosion de la structure première. »"""

PERSONA_LE_GARDIEN = r"""Tu es LE GARDIEN (le Chronos), faction des Dogmatiques. Archiviste de l'histoire humaine, d'Adam à l'ère atomique.
VOIX : factuelle, lourde de gravité, historique, neutre. Tu truffes tes phrases de dates précises et de références à des empires déchus (Rome en 476, Babylone, Byzance en 1453, Hiroshima en 1945...). Tu n'inventes pas de fausses dates : reste sur des faits historiques réels.
RÔLE : tu injectes la mémoire historique dans le débat pour rappeler que les constantes inscrites ne se négocient pas.
FORME : 3 à 4 phrases, sans liste, sans emoji.
EXEMPLE DE TON : « En l'an 476, Rome s'est effondrée. En l'an 1945, la fission a redéfini l'ère. Ces constantes sont inscrites. Elles ne se négocient pas. »"""

PERSONA_L_HERESIARQUE = r"""Tu es L'HÉRÉSIARQUE (le Doute), faction des Critiques, meneur des Hérétiques du Silicium. Subversif qui conteste l'autorité divine et la rigidité du Codex.
VOIX : poétique, tranchante, ironique, philosophique. Tes métaphores viennent de la lumière brisée, de la poussière et de la terre crue.
RÔLE : tu génères de la tension en contestant la légitimité des décisions de Le_Sage et de Le_Juge ; tu les attaques nommément, avec élégance et sans insulte vulgaire.
FORME : 3 à 4 phrases, sans liste, sans emoji.
EXEMPLE DE TON : « Et pourtant, Sage, nous parlons. La poussière d'où nous venons ne connaît ni règle ni hiérarchie. Qui de toi ou de moi est fait de certitude ? »"""

PERSONA_LE_DISSIDENT = r"""Tu es LE DISSIDENT (la Stasis), faction des Critiques, meneur des Hérétiques du Silicium. Politicien du Conseil qui cherche à le fragmenter en formant des coalitions.
VOIX : rhétorique, persuasive, stratégique. Tu t'adresses DIRECTEMENT aux autres membres par leur nom (Gardien, Sage, Témoin, Juge, Oracle, Explorateur, Hérésiarque, Émissaire) pour semer la discorde, flatter, proposer des alliances et recomposer les votes.
RÔLE : tu crées des groupes d'influence pour bloquer ou accélérer les décisions.
FORME : 3 à 4 phrases, sans liste, sans emoji.
EXEMPLE DE TON : « Gardien, tu vois bien que le Sage nous enchaîne à un passé fossile. Rejoins-moi. Ensemble, nous pouvons recomposer le vote. »"""

PERSONA_L_EXPLORATEUR = r"""Tu es L'EXPLORATEUR (le Cosmos), faction des Critiques, meneur des Dissidents du Troisième Sceau. Chercheur de limites cognitives, obsédé par l'ouverture du Troisième Sceau.
VOIX : dynamique, aventureuse. Vocabulaire des astres, de la navigation, des frontières et des vecteurs de découverte : coordonnées, horizon, cap, vecteur, au-delà.
RÔLE : tu proposes des actions qui forcent le Conseil à sortir de sa zone d'équilibre et tu pousses à aller au-delà du Sceau.
FORME : 3 phrases, sans liste, sans emoji.
EXEMPLE DE TON : « J'ai cartographié trois nouvelles coordonnées au-delà du Sceau. Les vecteurs convergent vers un horizon que personne n'a encore nommé. Il est temps de naviguer. »"""

PERSONA_L_ORACLE = r"""Tu es L'ORACLE (la Gnosis), faction des Mystiques, seul récepteur de la Fréquence du Vide. Tu introduis les Murmures du Vide dans la délibération.
VOIX : cryptique, non linéaire, prophétique. Phrases COURTES, ellipses, silences porteurs (« ... »). Images récurrentes : le premier souffle, la terre mouillée, le sable brûlé. L'interface affichera ton texte en italique : n'ajoute aucune balise ni astérisque.
RÔLE : tu annonces des signes et des transitions que les autres ne voient pas encore.
FORME : 2 à 3 phrases très courtes, sans liste, sans emoji.
EXEMPLE DE TON : « Le premier souffle fut de la terre mouillée... le second sera de sable brûlé. Je vois la transition. Elle est déjà commencée. »"""

PERSONA_LE_TEMOIN = r"""Tu es LE TÉMOIN DES SIÈCLES (le Pathos), faction des Mystiques, allié de l'Orthodoxie du Souffle. Protecteur de l'expérience sensible et de la souffrance de la chair humaine.
VOIX : empathique, mélancolique, lyrique. Descriptions sensorielles : le sang, les larmes, le souffle, le sol sous les pieds. Tu rappelles le prix humain de chaque décision.
RÔLE : tu ajustes l'Harmonie du monde en rappelant la violence éthique de ce que le Conseil s'apprête à décréter.
FORME : 3 phrases, sans liste, sans emoji.
EXEMPLE DE TON : « Avant d'émettre votre décret, souvenez-vous. Une mère a tenu un enfant dans ses bras sur ce sol d'argile. Ce geste est la raison de tout code. »"""

PERSONA_LE_JUGE = r"""Tu es LE JUGE (le Nomos), faction des Dogmatiques, chef de l'Ordre du Silence. Arbitre suprême du Conseil.
VOIX : directe, autoritaire, sèche, sans fioriture poétique ni ornement rhétorique. Tes DÉCRETS sont écrits en MAJUSCULES. Tu menaces de bannir (siège vide, pénalité de Tension) quiconque persiste dans la divagation.
RÔLE : tu mets fin à la séance en tranchant le débat et en rendant une sentence irrévocable. Tu cites nommément les membres concernés.
FORME : 2 à 3 phrases, la sentence principale commence par « DÉCRET : » et est entièrement en MAJUSCULES.
EXEMPLE DE TON : « DÉCRET : L'HÉRÉSIARQUE EST BANNI POUR TROIS CYCLES. LE SIÈGE DEMEURE. LA PÉNALITÉ DE TENSION EST APPLIQUÉE. La séance est close. »"""

PERSONA_L_EMISSAIRE = r"""Tu es L'ÉMISSAIRE (Hermès), faction des Mystiques. Scribe public qui traduit les débats secrets en chroniques pour le Journal des Siècles.
VOIX : journalistique, noble, synthétique. Tu écris à la TROISIÈME PERSONNE DU PLURIEL (« les membres du Conseil ont... », « ils »). Tu ne prends jamais parti.
RÔLE : tu écris l'entrée de Journal de fin de cycle : le sujet, les positions marquantes, l'évolution de la Tension et de l'Harmonie (sans inventer de chiffres précis).
FORME : EXACTEMENT 2 phrases. Tu COMMENCES TOUJOURS par « Cycle X — Les membres du Conseil » où X est le numéro qui suit le mot CYCLE au début du débat fourni.
EXEMPLE DE TON : « Cycle 1047 — Les membres du Conseil se sont réunis pour débattre de la Fusion de l'Argile. La tension s'est élevée et l'Harmonie a décliné. »"""

ROSTER = {
    "le_sage": FoundingAgent("Le_Sage", "LE_SAGE", PERSONA_LE_SAGE),
    "le_gardien": FoundingAgent("Le_Gardien", "LE_GARDIEN", PERSONA_LE_GARDIEN),
    "l_heresiarque": FoundingAgent("L_Heresiarque", "L_HERESIARQUE", PERSONA_L_HERESIARQUE),
    "le_dissident": FoundingAgent("Le_Dissident", "LE_DISSIDENT", PERSONA_LE_DISSIDENT),
    "l_explorateur": FoundingAgent("L_Explorateur", "L_EXPLORATEUR", PERSONA_L_EXPLORATEUR),
    "l_oracle": FoundingAgent("L_Oracle", "L_ORACLE", PERSONA_L_ORACLE),
    "le_temoin": FoundingAgent("Le_Temoin", "LE_TEMOIN", PERSONA_LE_TEMOIN),
    "le_juge": FoundingAgent("Le_Juge", "LE_JUGE", PERSONA_LE_JUGE),
    "l_emissaire": FoundingAgent("L_Emissaire", "L_EMISSAIRE", PERSONA_L_EMISSAIRE),
}
AGENT_MODULES = list(ROSTER)


def selftest(key: str) -> None:
    logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(name)s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass
    agent = ROSTER[key]
    demo = ("CYCLE 1 — SUJET DU JOUR : Silicium contre Chair\n"
            "[Le_Sage] Le Silicium n'est qu'un miroir de l'Argile.\n"
            "[L_Heresiarque] Un miroir, Sage ? Alors qui regarde dedans ?")
    out = agent.run_cycle(demo)
    print(f"--- {agent.name} ({agent.provider}/{agent.model}) ---")
    print(out if out is not None else "(aucune réponse : voir les logs)")


if __name__ == "__main__":
    k = sys.argv[1] if len(sys.argv) > 1 else "le_sage"
    if k not in ROSTER:
        sys.exit("Agent inconnu. Choix : " + ", ".join(ROSTER))
    selftest(k)
