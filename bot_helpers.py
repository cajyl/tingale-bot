"""
Runtime helpers for the template bot: environment validation, startup/result
banners, suppression of noisy upstream warnings, and what the public run log may
show (`proteger_journal`).

Kept separate from main.py so that file can focus on the bot's forecasting
logic.
"""
from __future__ import annotations

import copy
import logging
import os
import re
import sys
import traceback
import warnings
from typing import Any, Sequence


# Placeholder values shipped in .env.template. If a real env var still equals
# one of these the user forgot to replace it; we'd rather fail loudly here than
# inside the SDK three layers down.
_PLACEHOLDER_ENV_VALUES = {
    "1234567890",
    "REPLACE_ME",
    "your-token-here",
    "your-api-key-here",
}


def _is_real_env(name: str) -> bool:
    val = os.getenv(name)
    return bool(val and val.strip() and val.strip() not in _PLACEHOLDER_ENV_VALUES)


def silence_noisy_dependencies() -> None:
    """
    Quiet warnings from transitive deps that fire on import and confuse new
    users. Must be called *before* importing forecasting_tools.
    """
    warnings.filterwarnings(
        "ignore", message=r".*does not support cost tracking.*"
    )
    logging.getLogger("forecasting_tools.ai_models.model_tracker").setLevel(
        logging.ERROR
    )
    # Streamlit installs its own logger hierarchy; suppress via its own API.
    try:
        from streamlit.logger import set_log_level

        set_log_level("error")
    except ImportError:
        pass
    # LiteLLM is verbose at INFO; its WARNING level is enough for us.
    litellm_logger = logging.getLogger("LiteLLM")
    litellm_logger.setLevel(logging.WARNING)
    litellm_logger.propagate = False


# ---------------------------------------------------------------------------------------------------
# Journal public (audit du 24/12/2026). Le dépôt est public, donc les journaux des passages aussi, et ils
# restent en ligne 90 jours : ils montraient la recherche, les raisonnements et les prévisions de questions
# encore ouvertes, alors que le robot publie ses raisonnements en commentaires privés sur Metaculus.
# Seul ce qui est IMPRIMÉ change ici : ni la prévision, ni le commentaire publié, ni les invites.
# ---------------------------------------------------------------------------------------------------
# Identifiant de compte renvoyé par OpenRouter dans ses erreurs (« user_ » suivi d'une longue suite avec un chiffre).
_COMPTE = re.compile(r"user_(?=[A-Za-z0-9]*[0-9])[A-Za-z0-9]{10,}")
# GitHub lit comme une commande toute ligne qui commence par « :: » (espaces compris) ; le texte vient du web.
# Les espaces cherchés restent sur la ligne : avec « \s* », 20 000 lignes vides retiendraient le robot 9 secondes.
_COMMANDE = re.compile(r"(^|[\r\n])([^\S\r\n]*)::")
# Messages de main.py dont le texte est remplacé par sa taille.
_TEXTE_LONG = re.compile(
    r"\A(Found Research for URL \S+|Reasoning for URL \S+|Forecasted URL \S+ with prediction):\s(.*)\Z", re.S)
# Récapitulatif de forecasting-tools (log_report_summary) : prévision finale, prévision et raisonnement de
# chaque prévisionniste. On garde l'adresse, les erreurs, les coûts et la ligne finale de chaque question.
_RESUME = re.compile(r"(?<!<)<{10,} Summary >{10,}.*?(?:\n[^\S\r\n]*-{80,}\s*(?=URL: |Bot: )|\Z)", re.S)

# Dans ce récapitulatif, les erreurs citent elles aussi la réponse du modèle (vu le 23/12, question 47054).
_ERREURS_RESUME = re.compile(r"(\n[^\S\n]*Errors: )(?!\[\]\n)(.+?)(?=\n\[détail du rapport|\Z)", re.S)
_ECHEC_RESUME = re.compile(
    r"(❌ Exception: \w+ \| Message: )(.*?)(?=\n(?:✅ URL: |❌ Exception: )|\n\nStats for passing reports|\Z)", re.S)
# Ce qu'une erreur peut montrer. Les bibliothèques y recopient l'invite ou la réponse du modèle sous des formes trop
# variées pour les retirer une à une : on ne garde donc que ces repères, qui suffisent au diagnostic.
_ETAPE = re.compile(
    r"Encountered errors while (?:researching|predicting)|Error while processing question|Exception occurred during forecasting"
    r"|No JSON found|LLM answer is an empty string|returned no message content|Could not summarize research"
    r"|only got \d+(?=\. Errors)|minor exceptions occurred|Retrying function \w{1,60}|rejected the '\w{1,30}' parameter")
_REPERES = (
    _ETAPE,
    re.compile(r"https://www\.metaculus\.com/[\w/-]{0,80}questions/\d+"),
    re.compile(r"\b[A-Za-z_]{1,60}(?:Error|Exception|Timeout)\b"),
    re.compile(r'(?<=Exception - \{"error":\{)"message":"[^"\n]{1,200}"'),  # refus d'OpenRouter
    re.compile(r'"code":\s?\d{3}\b|\bHTTP \d{3}\b'),
    re.compile(r'[\w.-]{1,60}\.py", line \d{1,6}, in [\w<>]{1,60}'),
)
_TEXTES_ENTIERS = False  # vrai dans la zone de test seulement, posé par proteger_journal


def masquer(texte: Any) -> str:
    """Texte prêt pour le journal public : identifiant de compte caché, commandes de GitHub cassées."""
    texte = _COMPTE.sub("user_***", str(texte))
    return _COMMANDE.sub(r"\1\2: :", texte).replace("##[", "# #[")


def raccourcir(message: str) -> str:
    """Remplace par leur taille la recherche, les raisonnements et les prévisions d'une question."""
    m = _TEXTE_LONG.match(message)
    if m:
        return f"{m[1]} : [{len(m[2])} caractères, non journalisés]"
    message = _RESUME.sub(lambda r: f"[détail du rapport : {len(r[0])} caractères, non journalisés]\n\n", message)
    for motif in (_ERREURS_RESUME, _ECHEC_RESUME):
        message = motif.sub(lambda r: r[1] + reduire(r[2]), message)
    return message


def reduire(erreur: Any) -> str:
    """Une erreur, sans le texte qu'elle cite : sa taille et ses repères (étape, question, type, code, lignes du code)."""
    texte = str(erreur)
    reperes: list[str] = []
    for motif in _REPERES:
        vus = list(dict.fromkeys(m[0] for m in motif.finditer(texte)))
        reperes += vus[-6:]  # les dernières lignes du code sont les plus utiles
    return " ; ".join([f"[{len(texte)} caractères, non journalisés]", *reperes])


class JournalPublic(logging.Formatter):
    """Enveloppe la mise en forme d'origine. Les avertissements et les erreurs des bibliothèques sont réduits à leurs
    repères ; ceux de main.py, qui ne citent jamais un texte du modèle, restent entiers. Un défaut du filtre ne doit
    ni arrêter le robot ni laisser passer le texte : la ligne est alors remplacée par un avis."""

    def __init__(self, origine: logging.Formatter | None = None, textes_entiers: bool = False) -> None:
        super().__init__()
        self._origine = origine or logging.Formatter()
        self._textes_entiers = textes_entiers

    def format(self, record: logging.LogRecord) -> str:
        try:
            if self._textes_entiers:
                return masquer(self._origine.format(record))
            message, copie = record.getMessage(), copy.copy(record)
            if record.levelno <= logging.INFO:
                message = raccourcir(message)
            elif record.name != "__main__":
                message = reduire(message)
            if record.exc_info or record.exc_text:
                trace = record.exc_text or "".join(traceback.format_exception(*record.exc_info))
                message += "\nTrace : " + reduire(trace)
            copie.msg, copie.args, copie.exc_info, copie.exc_text = message, None, None, None
            return masquer(self._origine.format(copie))
        except Exception as exc:
            return f"{record.levelname} - [ligne non journalisée : filtre en défaut, {type(exc).__name__}]"


def _trace_publique(genre, valeur, trace) -> None:
    """Dernière erreur du passage (celle qui le fait échouer) : son type et ses repères, ou tout en zone de test."""
    try:
        texte = "".join(traceback.format_exception(genre, valeur, trace))
        print(masquer(texte if _TEXTES_ENTIERS else f"{genre.__name__} : {reduire(texte)}"), file=sys.stderr)
    except Exception as exc:
        print(f"[erreur finale non affichée : filtre en défaut, {type(exc).__name__}]", file=sys.stderr)


def proteger_journal(textes_entiers: bool = False) -> None:
    """À appeler une fois, après logging.basicConfig. `textes_entiers` garde la recherche, les raisonnements et
    les prévisions (zone de test seulement) ; l'identifiant de compte reste masqué."""
    global _TEXTES_ENTIERS
    _TEXTES_ENTIERS = textes_entiers
    try:
        for nom in (None, "LiteLLM", "LiteLLM Router", "LiteLLM Proxy"):
            for sortie in logging.getLogger(nom).handlers:
                if not isinstance(sortie.formatter, JournalPublic):
                    sortie.setFormatter(JournalPublic(sortie.formatter, textes_entiers))
        sys.excepthook = _trace_publique
    except Exception as exc:
        print(f"Journal non protégé ({type(exc).__name__})")


def check_environment(strict: bool = True) -> None:
    """
    Verify METACULUS_TOKEN is set; warn if no LLM key is configured. On
    failure with strict=True, exits the process with a non-zero status.
    """
    problems: list[str] = []

    if not _is_real_env("METACULUS_TOKEN"):
        problems.append(
            "METACULUS_TOKEN is missing or still a placeholder. "
            "Get one at https://www.metaculus.com/futureeval/participate/"
        )

    has_llm_key = any(
        _is_real_env(k)
        for k in ("OPENROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
    )
    if not has_llm_key:
        print(
            "⚠️  No LLM key set (OPENROUTER/OPENAI/ANTHROPIC). The bot will fall back\n"
            "    to the Metaculus LLM proxy. Free OpenRouter credits: "
            "https://forms.gle/aQdYMq9Pisrf1v7d8\n"
        )

    if problems:
        print("❌  Setup problems:")
        for p in problems:
            print(f"    • {p}")
        if strict:
            sys.exit(1)


def print_startup_banner(run_mode: str, will_publish: bool) -> None:
    publish = "publish=yes" if will_publish else "publish=no (dry run)"
    print(f"🤖  Running mode={run_mode}, {publish}\n")


def print_run_summary_banner(
    forecast_reports: Sequence[Any],
    will_publish: bool,
    tournament_url: str | None = None,
) -> None:
    """
    End-of-run summary printed via print() (not logger) so it survives log
    filtering. Shows count, per-question URLs, and any failure tracebacks.
    If tournament_url is given, it's included as a footer link.
    """
    # Lazy import so this module is usable in contexts where forecasting_tools
    # isn't installed (e.g. unit tests of the banner format).
    from forecasting_tools import ForecastReport

    valid = [r for r in forecast_reports if isinstance(r, ForecastReport)]
    exceptions = [r for r in forecast_reports if isinstance(r, BaseException)]
    banner = "=" * 80

    print()
    print(banner)

    if not forecast_reports:
        print("ℹ️   No new questions to forecast on this run.")
        print(banner)
        print()
        return

    if valid and not exceptions:
        verb = "submitted" if will_publish else "produced (dry run)"
        print(f"🎉  Bot {verb} {len(valid)} forecast(s).")
    elif valid and exceptions:
        print(
            f"⚠️   Partial — {len(valid)} succeeded, {len(exceptions)} failed."
        )
    else:
        print(f"❌  All {len(exceptions)} attempt(s) failed.")

    if valid:
        print()
        for r in valid:
            note = f"  (with {len(r.errors)} minor error(s))" if r.errors else ""
            print(f"  ✅ {r.question.page_url}{note}")
        if will_publish and tournament_url:
            print(f"\n  Tournament: {tournament_url}")

    if exceptions:
        print()
        for exc in exceptions:
            msg = masquer(exc if _TEXTES_ENTIERS else reduire(exc))
            if len(msg) > 400:
                msg = msg[:400] + "..."
            print(f"  ❌ {type(exc).__name__}: {msg}")

    print(banner)
    print()
