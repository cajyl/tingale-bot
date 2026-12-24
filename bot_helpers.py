"""
Runtime helpers for the template bot: environment validation, startup/result
banners, suppression of noisy upstream warnings, and what the public run log may
show (`proteger_journal`).

Kept separate from main.py so that file can focus on the bot's forecasting
logic.
"""
from __future__ import annotations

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


def masquer(texte: Any) -> str:
    """Texte prêt pour le journal public : identifiant de compte caché, commandes de GitHub cassées."""
    texte = _COMPTE.sub("user_***", str(texte))
    return _COMMANDE.sub(r"\1\2: :", texte).replace("##[", "# #[")


def raccourcir(message: str) -> str:
    """Remplace par leur taille la recherche, les raisonnements et les prévisions d'une question."""
    m = _TEXTE_LONG.match(message)
    if m:
        return f"{m[1]} : [{len(m[2])} caractères, non journalisés]"
    return _RESUME.sub(lambda r: f"[détail du rapport : {len(r[0])} caractères, non journalisés]\n\n", message)


class JournalPublic(logging.Formatter):
    """Enveloppe la mise en forme d'origine. Les avertissements et les erreurs gardent tout leur texte, qui sert
    au diagnostic. Un défaut du filtre ne doit jamais arrêter le robot : au pire, la ligne sort telle quelle."""

    def __init__(self, origine: logging.Formatter | None = None, textes_entiers: bool = False) -> None:
        super().__init__()
        self._origine = origine or logging.Formatter()
        self._textes_entiers = textes_entiers

    def format(self, record: logging.LogRecord) -> str:
        texte = self._origine.format(record)
        try:
            if record.levelno <= logging.INFO and not self._textes_entiers:
                message = record.getMessage()
                texte = texte.replace(message, raccourcir(message), 1)
        except Exception:
            pass
        try:
            return masquer(texte)
        except Exception:
            return texte


def _trace_publique(genre, valeur, trace) -> None:
    """Dernière erreur du passage (celle qui le fait échouer) : même trace qu'avant, masquée."""
    print(masquer("".join(traceback.format_exception(genre, valeur, trace))), file=sys.stderr, end="")


def proteger_journal(textes_entiers: bool = False) -> None:
    """À appeler une fois, après logging.basicConfig. `textes_entiers` garde la recherche, les raisonnements et
    les prévisions (zone de test seulement) ; l'identifiant de compte reste masqué."""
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
            msg = masquer(exc)
            if len(msg) > 200:
                msg = msg[:200] + "..."
            print(f"  ❌ {type(exc).__name__}: {msg}")

    print(banner)
    print()
