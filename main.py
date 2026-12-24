import argparse
import asyncio
import contextvars
import logging
import re
import json
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal

import dotenv

# Runtime helpers (env validation, banners, dependency-warning suppression).
from bot_helpers import (
    check_environment,
    print_run_summary_banner,
    print_startup_banner,
    proteger_journal,
    silence_noisy_dependencies,
)

silence_noisy_dependencies()

# Market Pulse : prévision refaite la veille de l'instant de notation (pré-enregistrement E001 du 13/11/2026).
from marketpulse_veille import (
    MARKET_PULSE_ID,
    choisir_veille,
    dates_de_question,
    marquer as marquer_veille,
    non_epuisees,
    fmt as fmt_date,
    instant_de_notation,
)

# AskNews sur Fall FutureEval (pré-enregistrement E001 du 17/11/2026), éteint par défaut : logique dans
# asknews_fall.py (bibliothèque standard seulement, testée par test_asknews_fall.py).
from asknews_fall import AskNewsFall, ZONE_DE_TEST, assembler as assembler_recherche, tournois_autorises

from forecasting_tools import (
    AskNewsSearcher,
    BinaryQuestion,
    ForecastBot,
    GeneralLlm,
    MetaculusClient,
    MetaculusQuestion,
    MultipleChoiceQuestion,
    NumericDistribution,
    NumericQuestion,
    DateQuestion,
    DatePercentile,
    Percentile,
    ConditionalQuestion,
    ConditionalPrediction,
    PredictionTypes,
    PredictionAffirmed,
    BinaryPrediction,
    PredictedOptionList,
    ReasonedPrediction,
    SmartSearcher,
    clean_indents,
    structure_output,
)

dotenv.load_dotenv()
logger = logging.getLogger(__name__)


##################################### MESURE DU COÛT #####################################
# Mesure par question (pré-enregistrement E001 du 13/11/2026) : jetons d'entrée, de sortie (réflexion
# comprise : chez Anthropic, output_tokens compte les jetons de réflexion), coût estimé et durée.
# Le coût est recalculé ici à partir des jetons et des prix vérifiés le 13/11/2026 (compétence claude-api,
# tarifs Anthropic en dollars par million de jetons), sans dépendre de la table de prix de litellm ;
# pour les autres modèles (sonar via OpenRouter), on reprend le coût calculé par litellm, s'il en a un.
PRIX_PAR_MILLION = {
    # modèle : (entrée, sortie, seuil d'entrée au-delà duquel le second tarif s'applique, entrée, sortie)
    "claude-opus-5-5": (4.00, 20.00, None, None, None),
    "claude-haiku-5-5": (0.10, 0.50, 100_000, 0.50, 2.50),
}

_MESURE_QUESTION: contextvars.ContextVar[dict | None] = contextvars.ContextVar("mesure_question", default=None)
MESURE_PASSAGE: list[dict] = []


def _cout_estime(modele: str, entree: int, sortie: int, cout_litellm: float) -> tuple[float, str]:
    nom = modele.split("/")[-1]
    prix = PRIX_PAR_MILLION.get(nom)
    if prix is None:
        return float(cout_litellm or 0.0), "litellm"
    p_in, p_out, seuil, p_in2, p_out2 = prix
    if seuil is not None and entree > seuil:
        p_in, p_out = p_in2, p_out2
    return (entree * p_in + sortie * p_out) / 1_000_000, "tarif"


class LlmMesure(GeneralLlm):
    """GeneralLlm qui note les jetons et le coût de chaque appel facturé (réussi ou non) dans la question
    en cours. Avec `repli_sur_reflexion=False`, une réponse sans texte final n'est jamais remplacée par le
    contenu de la réflexion : l'appel échoue et le gabarit le retente, plutôt que de publier ou de faire
    lire au parseur autre chose que la réponse finale."""

    def __init__(self, *args, repli_sur_reflexion: bool = True, **kwargs):
        super().__init__(*args, **kwargs)
        self._repli_sur_reflexion = repli_sur_reflexion

    async def _call_litellm(self, prompt):
        debut = time.monotonic()
        response = await super()._call_litellm(prompt)
        acc = _MESURE_QUESTION.get()
        if acc is not None:
            usage = getattr(response, "usage", None)
            entree = int(getattr(usage, "prompt_tokens", 0) or 0)
            sortie = int(getattr(usage, "completion_tokens", 0) or 0)
            cout_litellm = (getattr(response, "_hidden_params", None) or {}).get("response_cost") or 0.0
            cout, source = _cout_estime(self.model, entree, sortie, cout_litellm)
            fin = None
            try:
                fin = response.choices[0].finish_reason
            except (AttributeError, IndexError):
                pass
            ligne = acc["modeles"].setdefault(
                self.model, {"appels": 0, "entree": 0, "sortie": 0, "cout": 0.0, "source": source, "coupes": 0, "secondes": 0.0}
            )
            ligne["appels"] += 1
            ligne["entree"] += entree
            ligne["sortie"] += sortie
            ligne["cout"] += cout
            ligne["secondes"] += time.monotonic() - debut
            if fin == "length":
                ligne["coupes"] += 1
        return response

    def _answer_from_reasoning_content(self, message):
        if self._repli_sur_reflexion:
            return super()._answer_from_reasoning_content(message)
        logger.warning(f"Modèle {self.model} : pas de texte final dans la réponse ; la réflexion n'est pas reprise comme réponse.")
        return None


def journaliser_total_mesure() -> None:
    if not MESURE_PASSAGE:
        logger.info("MESURE TOTAL questions=0")
        return
    n = len(MESURE_PASSAGE)
    cout = sum(m["cout"] for m in MESURE_PASSAGE)
    entree = sum(m["entree"] for m in MESURE_PASSAGE)
    sortie = sum(m["sortie"] for m in MESURE_PASSAGE)
    duree = sum(m["duree_s"] for m in MESURE_PASSAGE)
    erreurs = sum(1 for m in MESURE_PASSAGE if m["statut"] != "ok")
    logger.info(
        f"MESURE TOTAL questions={n} erreurs={erreurs} entree={entree} sortie={sortie} "
        f"cout_usd={cout:.4f} cout_moyen_usd={cout / n:.4f} duree_moyenne_s={duree / n:.0f}"
    )


class FallTemplateBot2026(ForecastBot):
    """
    This is the template bot for the Fall 2026 FutureEval Bot Tournament.
    This is a copy of what is used by Metaculus to run the Metac Bots in our benchmark, provided as a template for new bot makers.
    This template is given as-is, and is use-at-your-own-risk.
    We have covered most test cases in forecasting-tools it may be worth double checking key components locally.
    So far our track record has been 1 mentionable bug per season (affecting forecasts for 1-2% of total questions)

    This bot is identical to SummerTemplateBot2026.

    The main entry point of this bot is `bot.forecast_on_tournament(tournament_id)` in the parent class.
    See the script at the bottom of the file for more details on how to run the bot.
    Ignoring the finer details, the general flow is:
    - Load questions from Metaculus
    - For each question
        - Execute run_research a number of times equal to research_reports_per_question
        - Execute respective run_forecast function `predictions_per_research_report * research_reports_per_question` times
        - Aggregate the predictions
        - Submit prediction (if publish_reports_to_metaculus is True)
    - Return a list of ForecastReport objects

    Alternatively, you can use the MetaculusClient to make a custom filter of questions to forecast on
    and forecast them with `bot.forecast_questions(questions)`

    Only the research and forecast functions need to be implemented in ForecastBot subclasses,
    though you may want to override other ForecastBot functions.
    In this example, you can change the prompts to be whatever you want since,
    structure_output uses an LLM to intelligently reformat the output into the needed structure.

    By default (i.e. 'tournament' mode), when you run this script, it will forecast on any open questions in the
    primary bot tournament and MiniBench. If you want to forecast on only one or the other, you can remove one
    of them from the 'tournament' mode code at the bottom of the file.

    You can experiment with what models work best with your bot by using the `llms` parameter when initializing the bot.
    You can initialize the bot with any number of models. For example,
    ```python
    my_bot = MyBot(
        ...
        llms={  # choose your model names or GeneralLlm llms here, otherwise defaults will be chosen for you
            "default": GeneralLlm(
                model="openrouter/openai/gpt-4o", # "anthropic/claude-sonnet-4-20250514", etc (see docs for litellm)
                temperature=0.3,
                timeout=40,
                allowed_tries=2,
            ),
            "summarizer": "openai/gpt-4o-mini",
            "researcher": "asknews/news-summaries",
            "parser": "openai/gpt-4o-mini",
        },
    )
    ```

    Then you can access the model in custom functions like this:
    ```python
    research_strategy = self.get_llm("researcher", "model_name")
    if research_strategy == "asknews/news-summaries":
        ...
    # OR
    summarizer = await self.get_llm("summarizer", "llm").invoke(prompt)
    # OR
    reasoning = await self.get_llm("default", "llm").invoke(prompt)
    ```

    If you end up having trouble with rate limits and want to try a more sophisticated rate limiter try:
    ```python
    from forecasting_tools import RefreshingBucketRateLimiter
    rate_limiter = RefreshingBucketRateLimiter(
        capacity=2,
        refresh_rate=1,
    ) # Allows 1 request per second on average with a burst of 2 requests initially. Set this as a class variable
    await self.rate_limiter.wait_till_able_to_acquire_resources(1) # 1 because it's consuming 1 request (use more if you are adding a token limit)
    ```
    Additionally OpenRouter has large rate limits immediately on account creation
    """

    _max_concurrent_questions = (
        1  # Set this to whatever works for your search-provider/ai-model rate limits
    )
    _concurrency_limiter = asyncio.Semaphore(_max_concurrent_questions)
    _structure_output_validation_samples = 2

    # Garde-fou de tentatives (avis risk-compliance du 24/10/2026, condition 2 de l'action Market
    # Pulse) : une question dont la prévision a échoué deux fois (parseur, modèle, réseau) n'est plus
    # tentée, quelle que soit la durée de sa fenêtre d'ouverture. Une tentative = une recherche lancée
    # (premier appel payant). Compteur persistant dans state/attempts.json, commité par le workflow ;
    # les succès en sont retirés à la fin du passage (forget_successes), les entrées vieillissent 30 jours.
    MAX_ATTEMPTS = 2
    ATTEMPTS_PATH = Path(__file__).resolve().parent / "state" / "attempts.json"
    ATTEMPTS_KEEP_DAYS = 30

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.attempts = self._load_attempts()
        # AskNews : branché après la création du client Metaculus (identifiant de Fall) ; None = éteint.
        # `tournoi_en_cours` est posé par la boucle des tournois avant chaque passage (voir plus bas).
        self.asknews: AskNewsFall | None = None
        self.tournoi_en_cours: str | None = None

    @classmethod
    def _load_attempts(cls) -> dict:
        try:
            data = json.loads(cls.ATTEMPTS_PATH.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        cutoff = (datetime.now(timezone.utc) - timedelta(days=cls.ATTEMPTS_KEEP_DAYS)).isoformat()
        return {k: v for k, v in data.items() if isinstance(v, dict) and str(v.get("last", "")) >= cutoff}

    def _save_attempts(self) -> None:
        self.ATTEMPTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        self.ATTEMPTS_PATH.write_text(
            json.dumps(self.attempts, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
        )

    @staticmethod
    def _question_key(question: MetaculusQuestion) -> str:
        return str(getattr(question, "id_of_post", None) or getattr(question, "id_of_question", None) or question.page_url)

    async def forecast_questions(self, questions, return_exceptions=False):
        kept, blocked = [], []
        for q in questions:
            if self.attempts.get(self._question_key(q), {}).get("attempts", 0) >= self.MAX_ATTEMPTS:
                blocked.append(q)
            else:
                kept.append(q)
        for q in blocked:
            logger.warning(f"Garde-fou : {q.page_url} déjà tentée {self.MAX_ATTEMPTS} fois sans succès, ignorée.")
        return await super().forecast_questions(kept, return_exceptions)

    def forget_successes(self, reports) -> None:
        """Retire du compteur les questions dont le rapport a abouti, puis écrit le fichier."""
        for r in reports:
            if not isinstance(r, BaseException) and getattr(r, "question", None) is not None:
                self.attempts.pop(self._question_key(r.question), None)
        self._save_attempts()

    async def forecast_on_tournament_avec_veille(self, tournament_id: int | str) -> list:
        """Market Pulse seulement : le passage normal, à l'identique de `forecast_on_tournament` de
        forecasting-tools 0.3.4 (lecture des questions ouvertes puis `forecast_questions`, qui saute les
        sous-questions déjà prévues), puis la prévision refaite la veille de la notation."""
        questions = self.metaculus_client.get_all_open_questions_from_tournament(tournament_id)
        reports = list(await self.forecast_questions(questions, return_exceptions=True))
        reports += await self.reprevoir_veille_de_notation(questions)
        return reports

    async def reprevoir_veille_de_notation(self, questions: list, maintenant: datetime | None = None) -> list:
        """Refait, avec la même chaîne (mêmes modèles, même publication), les sous-questions ouvertes déjà
        prévues dont l'instant de notation tombe dans les 24 heures et dont la dernière prévision est
        antérieure à (notation moins 24 heures) ; six au plus, choisies par `choisir_veille`.

        Les dates viennent de la lecture faite avant le passage normal : celui-ci ne touche pas aux
        sous-questions déjà prévues, leurs dernières prévisions n'ont donc pas bougé. L'heure courante est
        prise après le passage normal, pour ne jamais refaire une sous-question notée entre-temps.
        Compteur de tentatives : chaque essai passe par `run_research` (compté) et `forget_successes`
        (succès retirés) comme le reste ; un échec répété est arrêté par le garde-fou de deux tentatives,
        et un succès rend la condition fausse (dernière prévision postérieure à notation moins 24 heures).
        Journal public : identifiants et dates seulement, jamais la valeur d'une prévision."""
        maintenant = maintenant or datetime.now(timezone.utc)
        deja_prevues = [
            q for q in questions
            if q.already_forecasted and getattr(q.state, "value", q.state) == "open"
        ]
        # Plafond persistant : une sous-question n'est choisie que deux fois au plus (un essai, une reprise),
        # quoi que dise l'API ensuite. Le compteur vit dans state/attempts.json (clés « veille:<id> »),
        # commité par le workflow comme le garde-fou de tentatives.
        candidates = non_epuisees([dates_de_question(q) for q in deja_prevues], self.attempts)
        choisies = choisir_veille(candidates, maintenant)
        logger.info(
            f"Market Pulse, veille de la notation : {len(choisies)} sous-question(s) à refaire "
            f"sur {len(deja_prevues)} ouverte(s) déjà prévue(s) (heure courante {fmt_date(maintenant)})"
        )
        # Contrôle de lecture, identifiants et dates seulement : ce que le robot lit pour chaque sous-question
        # ouverte déjà prévue (une date « - » signalerait un champ absent de la réponse de l'API).
        for d in candidates[:40]:
            logger.info(
                f"VEILLE lue post={d['id_post']} question={d['id_question']} "
                f"notation={fmt_date(instant_de_notation(d))} derniere_prevision={fmt_date(d['derniere_prevision'])}"
            )
        for d in choisies:
            source = "spot" if d.get("spot_scoring_time") else "cloture"
            logger.info(
                f"VEILLE refaite post={d['id_post']} question={d['id_question']} "
                f"notation={fmt_date(instant_de_notation(d))} ({source}) cloture={fmt_date(d['scheduled_close_time'])} "
                f"derniere_prevision={fmt_date(d['derniere_prevision'])}"
            )
        if not choisies:
            return []
        for d in choisies:
            marquer_veille(self.attempts, d["id_question"], maintenant)
        self._save_attempts()  # écrit avant le premier appel payant : un passage interrompu compte quand même
        precedent = self.skip_previously_forecasted_questions
        # Seul moyen de forcer une question déjà prévue dans forecasting-tools 0.3.4 : le filtre
        # `already_forecasted` de ForecastBot.forecast_questions dépend de cette option. Elle n'est levée
        # que pour cet appel, puis remise à sa valeur.
        self.skip_previously_forecasted_questions = False
        try:
            reports = list(await self.forecast_questions([d["question"] for d in choisies], return_exceptions=True))
        finally:
            self.skip_previously_forecasted_questions = precedent
        for r in reports:
            if isinstance(r, BaseException):
                logger.warning(f"VEILLE échec : {type(r).__name__}")
            else:
                marquer_veille(self.attempts, r.question.id_of_question, maintenant, termine=True)
                logger.info(f"VEILLE terminée post={r.question.id_of_post} question={r.question.id_of_question}")
        self._save_attempts()
        return reports

    async def _run_individual_question(self, question: MetaculusQuestion):
        # Mesure par question : chaque appel de modèle de la question (recherche, 5 prévisions, parseur)
        # s'ajoute à l'accumulateur porté par la variable de contexte, héritée par les tâches filles.
        acc = {"modeles": {}}
        jeton = _MESURE_QUESTION.set(acc)
        debut = time.monotonic()
        statut = "ok"
        try:
            return await super()._run_individual_question(question)
        except BaseException:
            statut = "erreur"
            raise
        finally:
            _MESURE_QUESTION.reset(jeton)
            duree = time.monotonic() - debut
            modeles = acc["modeles"]
            mesure = {
                "url": question.page_url,
                "type": type(question).__name__,
                "statut": statut,
                "entree": sum(m["entree"] for m in modeles.values()),
                "sortie": sum(m["sortie"] for m in modeles.values()),
                "cout": sum(m["cout"] for m in modeles.values()),
                "duree_s": duree,
            }
            MESURE_PASSAGE.append(mesure)
            detail = "; ".join(
                f"{nom} appels={m['appels']} entree={m['entree']} sortie={m['sortie']} "
                f"cout_usd={m['cout']:.4f} ({m['source']}) coupes={m['coupes']} secondes_cumulees={m['secondes']:.0f}"
                for nom, m in modeles.items()
            )
            logger.info(
                f"MESURE question={mesure['url']} type={mesure['type']} statut={statut} "
                f"entree={mesure['entree']} sortie={mesure['sortie']} cout_usd={mesure['cout']:.4f} "
                f"duree_s={duree:.0f} | {detail}"
            )

    ##################################### RESEARCH #####################################

    async def run_research(self, question: MetaculusQuestion) -> str:
        async with self._concurrency_limiter:
            # Une tentative est comptée dès que la recherche (premier appel payant) démarre.
            entry = self.attempts.setdefault(self._question_key(question), {"attempts": 0, "url": question.page_url})
            entry["attempts"] += 1
            entry["last"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self._save_attempts()
            research = ""
            researcher = self.get_llm("researcher")

            prompt = self._get_research_prompt(question, researcher)

            if isinstance(researcher, GeneralLlm):
                research = await researcher.invoke(prompt)
            elif (
                researcher == "asknews/news-summaries"
                or researcher == "asknews/deep-research/low-depth"
                or researcher == "asknews/deep-research/medium-depth"
                or researcher == "asknews/deep-research/high-depth"
            ):
                research = await AskNewsSearcher().call_preconfigured_version(
                    researcher, prompt
                )
            elif researcher.startswith("smart-searcher"):
                model_name = researcher.removeprefix("smart-searcher/")
                searcher = SmartSearcher(
                    model=model_name,
                    temperature=0,
                    num_searches_to_run=2,
                    num_sites_per_search=10,
                    use_advanced_filters=False,
                )
                research = await searcher.invoke(prompt)
            elif not researcher or researcher == "None" or researcher == "no_research":
                research = ""
            else:
                research = await self.get_llm("researcher", "llm").invoke(prompt)
            # AskNews (Fall FutureEval seulement, interrupteur ASKNEWS_ENABLED) : appelé après sonar, sous le
            # même verrou de concurrence, donc un appel à la fois ; ses actualités passent en tête, la synthèse
            # de sonar suit inchangée. Toute erreur donne sonar seul : rien ne remonte à la question, et le
            # compteur de tentatives, déjà incrémenté plus haut, ne change pas de comportement.
            if self.asknews is not None and self.asknews.concerne(self.tournoi_en_cours):
                try:
                    bloc = await self.asknews.actualites(question.page_url, question.question_text)
                except Exception as exc:  # ceinture : actualites() ne lève déjà rien d'ordinaire
                    logger.warning(f"ASKNEWS question={question.page_url} statut=repli erreur={type(exc).__name__}")
                    bloc = None
                # Journal public (dépôt public) : la synthèse de sonar comme avant ; du bloc AskNews, seulement
                # la taille. Le texte des articles ne va que dans le rapport remis au modèle de prévision.
                marque = f"[AskNews : {len(bloc)} caractères en tête du rapport, non journalisés]\n" if bloc is not None else ""
                logger.info(f"Found Research for URL {question.page_url}:\n{marque}{research}")
                return assembler_recherche(bloc, research)
            logger.info(f"Found Research for URL {question.page_url}:\n{research}")
            return research

    @staticmethod
    def _get_research_prompt(
        question: MetaculusQuestion, researcher: str | GeneralLlm
    ) -> str:
        if GeneralLlm.to_model_name(researcher) == "asknews/news-summaries":
            return question.question_text

        prompt = clean_indents(
            f"""
            You are an assistant to a superforecaster.
            The superforecaster will give you a question they intend to forecast on.
            To be a great assistant, you generate a concise but detailed rundown of the most relevant news, including if the question would resolve Yes or No based on current information.
            You do not produce forecasts yourself.

            Question:
            {question.question_text}

            This question's outcome will be determined by the specific criteria below:
            {question.resolution_criteria}

            {question.fine_print}
            """
        )
        return prompt

    ##################################### BINARY QUESTIONS #####################################

    async def _run_forecast_on_binary(
        self, question: BinaryQuestion, research: str
    ) -> ReasonedPrediction[float]:
        prompt = clean_indents(
            f"""
            You are a professional forecaster interviewing for a job.

            Your interview question is:
            {question.question_text}

            Question background:
            {question.background_info}


            This question's outcome will be determined by the specific criteria below. These criteria have not yet been satisfied:
            {question.resolution_criteria}

            {question.fine_print}


            Your research assistant says:
            {research}

            Today is {datetime.now().strftime("%Y-%m-%d")}.

            Before answering you write:
            (a) The time left until the outcome to the question is known.
            (b) The status quo outcome if nothing changed.
            (c) A brief description of a scenario that results in a No outcome.
            (d) A brief description of a scenario that results in a Yes outcome.

            You write your rationale remembering that good forecasters put extra weight on the status quo outcome since the world changes slowly most of the time.
            {self._get_conditional_disclaimer_if_necessary(question)}

            The last thing you write is your final answer as: "Probability: ZZ%", 0-100
            """
        )

        return await self._binary_prompt_to_forecast(question, prompt)

    async def _binary_prompt_to_forecast(
        self,
        question: BinaryQuestion,
        prompt: str,
    ) -> ReasonedPrediction[float]:
        reasoning = await self.get_llm("default", "llm").invoke(prompt)
        logger.info(f"Reasoning for URL {question.page_url}: {reasoning}")
        parsing_instructions = clean_indents(
            f"""
            The text given to you is trying to give a probability forecast for a binary question.
            {self._create_resolved_question_parsing_message()}
            """
        )
        binary_prediction: BinaryPrediction = await structure_output(
            reasoning,
            BinaryPrediction,
            model=self.get_llm("parser", "llm"),
            num_validation_samples=self._structure_output_validation_samples,
            additional_instructions=parsing_instructions,
        )
        decimal_pred = max(0.01, min(0.99, binary_prediction.prediction_in_decimal))

        logger.info(
            f"Forecasted URL {question.page_url} with prediction: {decimal_pred}."
        )
        return ReasonedPrediction(prediction_value=decimal_pred, reasoning=reasoning)

    ##################################### MULTIPLE CHOICE QUESTIONS #####################################

    async def _run_forecast_on_multiple_choice(
        self, question: MultipleChoiceQuestion, research: str
    ) -> ReasonedPrediction[PredictedOptionList]:
        prompt = clean_indents(
            f"""
            You are a professional forecaster interviewing for a job.

            Your interview question is:
            {question.question_text}

            The options are: {question.options}


            Background:
            {question.background_info}

            {question.resolution_criteria}

            {question.fine_print}


            Your research assistant says:
            {research}

            Today is {datetime.now().strftime("%Y-%m-%d")}.

            Before answering you write:
            (a) The time left until the outcome to the question is known.
            (b) The status quo outcome if nothing changed.
            (c) A description of a scenario that results in an unexpected outcome.

            {self._get_conditional_disclaimer_if_necessary(question)}
            You write your rationale remembering that (1) good forecasters put extra weight on the status quo outcome since the world changes slowly most of the time, and (2) good forecasters leave some moderate probability on most options to account for unexpected outcomes.

            The last thing you write is your final probabilities for the N options in this order {question.options} as:
            Option_A: Probability_A
            Option_B: Probability_B
            ...
            Option_N: Probability_N
            """
        )
        return await self._multiple_choice_prompt_to_forecast(question, prompt)

    async def _multiple_choice_prompt_to_forecast(
        self,
        question: MultipleChoiceQuestion,
        prompt: str,
    ) -> ReasonedPrediction[PredictedOptionList]:
        parsing_instructions = clean_indents(
            f"""
            Make sure that all option names are one of the following:
            {question.options}

            The text you are parsing may prepend these options with some variation of "Option" which you should remove if not part of the option names I just gave you.
            Additionally, you may sometimes need to parse a 0% probability. Please do not skip options with 0% but rather make it an entry in your final list with 0% probability.
            {self._create_resolved_question_parsing_message()}
            """
        )
        reasoning = await self.get_llm("default", "llm").invoke(prompt)
        logger.info(f"Reasoning for URL {question.page_url}: {reasoning}")
        predicted_option_list: PredictedOptionList = await structure_output(
            text_to_structure=reasoning,
            output_type=PredictedOptionList,
            model=self.get_llm("parser", "llm"),
            num_validation_samples=self._structure_output_validation_samples,
            additional_instructions=parsing_instructions,
        )

        logger.info(
            f"Forecasted URL {question.page_url} with prediction: {predicted_option_list}."
        )
        return ReasonedPrediction(
            prediction_value=predicted_option_list, reasoning=reasoning
        )

    ##################################### NUMERIC QUESTIONS #####################################

    async def _run_forecast_on_numeric(
        self, question: NumericQuestion, research: str
    ) -> ReasonedPrediction[NumericDistribution]:
        upper_bound_message, lower_bound_message = (
            self._create_upper_and_lower_bound_messages(question)
        )
        prompt = clean_indents(
            f"""
            You are a professional forecaster interviewing for a job.

            Your interview question is:
            {question.question_text}

            Background:
            {question.background_info}

            {question.resolution_criteria}

            {question.fine_print}

            Units for answer: {question.unit_of_measure if question.unit_of_measure else "Not stated (please infer this)"}

            Your research assistant says:
            {research}

            Today is {datetime.now().strftime("%Y-%m-%d")}.

            {lower_bound_message}
            {upper_bound_message}

            Formatting Instructions:
            - Please notice the units requested and give your answer in these units (e.g. whether you represent a number as 1,000,000 or 1 million).
            - Never use scientific notation.
            - Always start with a smaller number (more negative if negative) and then increase from there. The value for percentile 10 should always be less than the value for percentile 20, and so on.

            Before answering you write:
            (a) The time left until the outcome to the question is known.
            (b) The outcome if nothing changed.
            (c) The outcome if the current trend continued.
            (d) The expectations of experts and markets.
            (e) A brief description of an unexpected scenario that results in a low outcome.
            (f) A brief description of an unexpected scenario that results in a high outcome.

            {self._get_conditional_disclaimer_if_necessary(question)}
            You remind yourself that good forecasters are humble and set wide 90/10 confidence intervals to account for unknown unknowns.

            The last thing you write is your final answer as:
            "
            Percentile 10: XX (lowest number value)
            Percentile 20: XX
            Percentile 40: XX
            Percentile 60: XX
            Percentile 80: XX
            Percentile 90: XX (highest number value)
            "
            """
        )
        return await self._numeric_prompt_to_forecast(question, prompt)

    async def _numeric_prompt_to_forecast(
        self,
        question: NumericQuestion,
        prompt: str,
    ) -> ReasonedPrediction[NumericDistribution]:
        reasoning = await self.get_llm("default", "llm").invoke(prompt)
        logger.info(f"Reasoning for URL {question.page_url}: {reasoning}")
        parsing_instructions = clean_indents(
            f"""
            The text given to you is trying to give a forecast distribution for a numeric question.
            - This text is trying to answer the numeric question: "{question.question_text}".
            {self._create_single_distribution_parsing_message(question)}
            {self._create_resolved_question_parsing_message()}
            - When parsing the text, please make sure to give the values (the ones assigned to percentiles) in terms of the correct units.
            - The units for the forecast are: {question.unit_of_measure}
            - Your work will be shown publicly with these units stated verbatim after the numbers your parse.
            - As an example, someone else guessed that the answer will be between {question.lower_bound} {question.unit_of_measure} and {question.upper_bound} {question.unit_of_measure}, so the numbers parsed from an answer like this would be verbatim "{question.lower_bound}" and "{question.upper_bound}".
            - If the answer doesn't give the answer in the correct units, you should parse it in the right units. For instance if the answer gives numbers as $500,000,000 and units are "B $" then you should parse the answer as 0.5 (since $500,000,000 is $0.5 billion).
            - If percentiles are not explicitly given (e.g. only a single value is given) please don't return a parsed output, but rather indicate that the answer is not explicitly given in the text.
            - Turn any values that are in scientific notation into regular numbers.
            """
        )
        percentile_list: list[Percentile] = await structure_output(
            reasoning,
            list[Percentile],
            model=self.get_llm("parser", "llm"),
            additional_instructions=parsing_instructions,
            num_validation_samples=self._structure_output_validation_samples,
        )
        prediction = NumericDistribution.from_question(percentile_list, question)
        logger.info(
            f"Forecasted URL {question.page_url} with prediction: {prediction.declared_percentiles}."
        )
        return ReasonedPrediction(prediction_value=prediction, reasoning=reasoning)

    ##################################### DATE QUESTIONS #####################################

    async def _run_forecast_on_date(
        self, question: DateQuestion, research: str
    ) -> ReasonedPrediction[NumericDistribution]:
        upper_bound_message, lower_bound_message = (
            self._create_upper_and_lower_bound_messages(question)
        )
        prompt = clean_indents(
            f"""
            You are a professional forecaster interviewing for a job.

            Your interview question is:
            {question.question_text}

            Background:
            {question.background_info}

            {question.resolution_criteria}

            {question.fine_print}

            Your research assistant says:
            {research}

            Today is {datetime.now().strftime("%Y-%m-%d")}.

            {lower_bound_message}
            {upper_bound_message}

            Formatting Instructions:
            - This is a date question, and as such, the answer must be expressed in terms of dates.
            - The dates must be written in the format of YYYY-MM-DD. If hours matter, please append the date with the hour in UTC and military time: YYYY-MM-DDTHH:MM:SSZ. No other formatting is allowed.
            - Always start with a lower date chronologically and then increase from there.
            - Do NOT forget this. The dates must be written in chronological order starting at the earliest time at percentile 10 and increasing from there.

            Before answering you write:
            (a) The time left until the outcome to the question is known.
            (b) The outcome if nothing changed.
            (c) The outcome if the current trend continued.
            (d) The expectations of experts and markets.
            (e) A brief description of an unexpected scenario that results in a low outcome.
            (f) A brief description of an unexpected scenario that results in a high outcome.

            {self._get_conditional_disclaimer_if_necessary(question)}
            You remind yourself that good forecasters are humble and set wide 90/10 confidence intervals to account for unknown unknowns.

            The last thing you write is your final answer as:
            "
            Percentile 10: YYYY-MM-DD (oldest date)
            Percentile 20: YYYY-MM-DD
            Percentile 40: YYYY-MM-DD
            Percentile 60: YYYY-MM-DD
            Percentile 80: YYYY-MM-DD
            Percentile 90: YYYY-MM-DD (newest date)
            "
            """
        )
        forecast = await self._date_prompt_to_forecast(question, prompt)
        return forecast

    async def _date_prompt_to_forecast(
        self,
        question: DateQuestion,
        prompt: str,
    ) -> ReasonedPrediction[NumericDistribution]:
        reasoning = await self.get_llm("default", "llm").invoke(prompt)
        logger.info(f"Reasoning for URL {question.page_url}: {reasoning}")
        parsing_instructions = clean_indents(
            f"""
            The text given to you is trying to give a forecast distribution for a date question.
            - This text is trying to answer the question: "{question.question_text}".
            {self._create_single_distribution_parsing_message(question)}
            {self._create_resolved_question_parsing_message()}
            - As an example, someone else guessed that the answer will be between {question.lower_bound} and {question.upper_bound}, so the numbers parsed from an answer like this would be verbatim "{question.lower_bound}" and "{question.upper_bound}".
            - The output is given as dates/times please format it into a valid datetime parsable string. Assume midnight UTC if no hour is given.
            - If percentiles are not explicitly given (e.g. only a single value is given) please don't return a parsed output, but rather indicate that the answer is not explicitly given in the text.
            """
        )
        date_percentile_list: list[DatePercentile] = await structure_output(
            reasoning,
            list[DatePercentile],
            model=self.get_llm("parser", "llm"),
            additional_instructions=parsing_instructions,
            num_validation_samples=self._structure_output_validation_samples,
        )

        percentile_list = [
            Percentile(
                percentile=percentile.percentile,
                value=percentile.value.timestamp(),
            )
            for percentile in date_percentile_list
        ]
        prediction = NumericDistribution.from_question(percentile_list, question)
        logger.info(
            f"Forecasted URL {question.page_url} with prediction: {prediction.declared_percentiles}."
        )
        return ReasonedPrediction(prediction_value=prediction, reasoning=reasoning)

    def _create_resolved_question_parsing_message(self) -> str:
        return "- If the text concludes that the question has already resolved *in the past* (i.e. it treats the question as decided rather than something to forecast), please DO NOT return a parsed output, even if a final forecast is also given. Instead indicate that the answer is not explicitly given in the text.\n"

    def _create_single_distribution_parsing_message(
        self, question: NumericQuestion | DateQuestion
    ) -> str:
        message = (
            "- The text may contain multiple percentile distributions (e.g. forecasts for several related questions/entities, or intermediate drafts before a final answer). You must return exactly ONE distribution: the single final distribution that answers the question stated above.\n"
            "- Never merge or concatenate percentile lists that refer to different entities, options, or scenarios. Each percentile should appear at most once in your output.\n"
            "- If there are multiple final distributions and you cannot tell which one answers the question stated above, do not guess or combine them. Instead indicate that the answer is not explicitly given in the text."
        )
        if question.group_question_option is not None:
            message += (
                f'\n- This question is specifically about "{question.group_question_option}" (one subquestion within a group of related questions). '
                f'If the text gives distributions for multiple subjects, return only the distribution for "{question.group_question_option}".'
            )
        return message

    def _create_upper_and_lower_bound_messages(
        self, question: NumericQuestion | DateQuestion
    ) -> tuple[str, str]:
        if isinstance(question, NumericQuestion):
            if question.nominal_upper_bound is not None:
                upper_bound_number = question.nominal_upper_bound
            else:
                upper_bound_number = question.upper_bound
            if question.nominal_lower_bound is not None:
                lower_bound_number = question.nominal_lower_bound
            else:
                lower_bound_number = question.lower_bound
            unit_of_measure = question.unit_of_measure
        elif isinstance(question, DateQuestion):
            upper_bound_number = question.upper_bound.date().isoformat()
            lower_bound_number = question.lower_bound.date().isoformat()
            unit_of_measure = ""
        else:
            raise ValueError()

        if question.open_upper_bound:
            upper_bound_message = f"The question creator thinks the number is likely not higher than {upper_bound_number} {unit_of_measure}."
        else:
            upper_bound_message = f"The outcome can not be higher than {upper_bound_number} {unit_of_measure}."

        if question.open_lower_bound:
            lower_bound_message = f"The question creator thinks the number is likely not lower than {lower_bound_number} {unit_of_measure}."
        else:
            lower_bound_message = f"The outcome can not be lower than {lower_bound_number} {unit_of_measure}."
        return upper_bound_message, lower_bound_message

    ##################################### CONDITIONAL QUESTIONS #####################################

    async def _run_forecast_on_conditional(
        self, question: ConditionalQuestion, research: str
    ) -> ReasonedPrediction[ConditionalPrediction]:
        parent_info, full_research = await self._get_question_prediction_info(
            question.parent, research, "parent"
        )
        child_info, full_research = await self._get_question_prediction_info(
            question.child, research, "child"
        )
        yes_info, full_research = await self._get_question_prediction_info(
            question.question_yes, full_research, "yes"
        )
        no_info, full_research = await self._get_question_prediction_info(
            question.question_no, full_research, "no"
        )
        full_reasoning = clean_indents(
            f"""
            ## Parent Question Reasoning
            {parent_info.reasoning}
            ## Child Question Reasoning
            {child_info.reasoning}
            ## Yes Question Reasoning
            {yes_info.reasoning}
            ## No Question Reasoning
            {no_info.reasoning}
        """
        )
        full_prediction = ConditionalPrediction(
            parent=parent_info.prediction_value,  # type: ignore
            child=child_info.prediction_value,  # type: ignore
            prediction_yes=yes_info.prediction_value,  # type: ignore
            prediction_no=no_info.prediction_value,  # type: ignore
        )
        return ReasonedPrediction(
            reasoning=full_reasoning, prediction_value=full_prediction
        )

    async def _get_question_prediction_info(
        self, question: MetaculusQuestion, research: str, question_type: str
    ) -> tuple[ReasonedPrediction[PredictionTypes | PredictionAffirmed], str]:
        from forecasting_tools.data_models.data_organizer import DataOrganizer

        previous_forecasts = question.previous_forecasts
        if (
            question_type in ["parent", "child"]
            and previous_forecasts
            and question_type not in self.force_reforecast_in_conditional
        ):
            # TODO: add option to not affirm current parent/child forecasts, create new forecast
            previous_forecast = previous_forecasts[-1]
            current_utc_time = datetime.now(timezone.utc)
            if (
                previous_forecast.timestamp_end is None
                or previous_forecast.timestamp_end > current_utc_time
            ):
                pretty_value = DataOrganizer.get_readable_prediction(previous_forecast)  # type: ignore
                prediction = ReasonedPrediction(
                    prediction_value=PredictionAffirmed(),
                    reasoning=f"Already existing forecast reaffirmed at {pretty_value}.",
                )
                return (prediction, research)  # type: ignore
        info = await self._make_prediction(question, research)
        full_research = self._add_reasoning_to_research(research, info, question_type)
        return info, full_research  # type: ignore

    def _add_reasoning_to_research(
        self,
        research: str,
        reasoning: ReasonedPrediction[PredictionTypes],
        question_type: str,
    ) -> str:
        from forecasting_tools.data_models.data_organizer import DataOrganizer

        question_type = question_type.title()
        return clean_indents(
            f"""
            {research}
            ---
            ## {question_type} Question Information
            You have previously forecasted the {question_type} Question to the value: {DataOrganizer.get_readable_prediction(reasoning.prediction_value)}
            This is relevant information for your current forecast, but it is NOT your current forecast, but previous forecasting information that is relevant to your current forecast.
            The reasoning for the {question_type} Question was as such:
            ```
            {reasoning.reasoning}
            ```
            This is absolutely essential: do NOT use this reasoning to re-forecast the {question_type} question.
            """
        )

    def _get_conditional_disclaimer_if_necessary(
        self, question: MetaculusQuestion
    ) -> str:
        if question.conditional_type not in ["yes", "no"]:
            return ""
        return clean_indents(
            """
            As you are given a conditional question with a parent and child, you are to only forecast the **CHILD** question, given the parent question's resolution.
            You never re-forecast the parent question under any circumstances, but you use probabilistic reasoning, strongly considering the parent question's resolution, to forecast the child question.
            """
        )


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    parser = argparse.ArgumentParser(description="Run the template forecasting bot")
    parser.add_argument(
        "--mode",
        type=str,
        choices=["tournament", "metaculus_cup", "test_questions"],
        default="tournament",
        help="What to forecast on (default: tournament)",
    )
    parser.add_argument(
        "--no-publish",
        action="store_true",
        help="Passage à blanc : aucune prévision publiée sur Metaculus (validation du parseur sur un tournoi).",
    )
    parser.add_argument(
        "--only",
        default=None,
        help="Mode tournament : ne traiter que ce tournoi (identifiant ou slug, ex. market-pulse-26q4).",
    )
    # Options d'essai (workflow « Test Bot », zone de test seulement) : le passage de production ne les
    # passe pas et garde les valeurs par défaut.
    parser.add_argument(
        "--max-questions",
        type=int,
        default=None,
        help="Mode test_questions : ne traiter que N questions, choisies en alternant les types.",
    )
    parser.add_argument(
        "--effort",
        choices=["low", "medium", "high"],
        default="high",
        help="Niveau de raisonnement du modèle de prévision (défaut : high).",
    )
    parser.add_argument(
        "--predictions",
        type=int,
        choices=[1, 2, 3, 4, 5],
        default=5,
        help="Prévisions par question (défaut : 5).",
    )
    args = parser.parse_args()
    if args.mode != "test_questions":
        if args.max_questions is not None or args.effort != "high" or args.predictions != 5:
            parser.error("--max-questions, --effort et --predictions sont réservées au mode test_questions.")
    run_mode: Literal["tournament", "metaculus_cup", "test_questions"] = args.mode

    # Journal public : change seulement ce qui est imprimé, jamais une prévision ni un commentaire publié. La zone
    # de test garde ses textes entiers : elle sert à relire le robot.
    proteger_journal(textes_entiers=run_mode == "test_questions")
    check_environment(strict=True)
    publish_to_metaculus = not args.no_publish
    print_startup_banner(run_mode, will_publish=publish_to_metaculus)

    # Modèles. Depuis le 25/10/2026, deux configurations, choisies par la présence de la clé :
    #   - ANTHROPIC_API_KEY présente (crédits API Claude offerts au sponsor, 200 $/mois) : raisonnement
    #     sur Claude Opus 5.5 (tête du classement des modèles FutureEval : Claude Opus 5 High 15,9 contre
    #     GPT-5 High 11,0 au 24/10), résumé et parseur sur Claude Haiku 5.5 ; la recherche reste sur
    #     perplexity/sonar via OpenRouter (recherche web ancrée, bon marché).
    #   - sinon, configuration OpenRouter du 19/10 : perplexity/sonar, gpt-5-mini, gpt-4.1-mini.
    # Le gabarit pointait sur `openai/gpt-4o-search-preview`, sans endpoint sur OpenRouter (404 au
    # premier test). Toute évolution de ce choix se fait une variable à la fois, avec sa mesure (E001).
    use_claude = bool(os.environ.get("ANTHROPIC_API_KEY", "").strip())
    if use_claude:
        # 13/11/2026, E001 (pré-enregistrement du 13/11) : raisonnement approfondi « high » sur Opus 5.5.
        # Vérifié dans la compétence claude-api : sur claude-opus-5-5, la réflexion adaptative est toujours
        # active (effort par défaut « medium ») ; la profondeur se règle par output_config.effort ;
        # temperature est refusée (400, le gabarit la retirait après un premier refus) ; la réflexion compte
        # dans max_tokens. litellm 1.80.10 traduit reasoning_effort en thinking.budget_tokens, refusé (400)
        # par ce modèle : on passe donc les paramètres bruts de l'API (thinking, output_config), que litellm
        # transmet tels quels. Avant, max_tokens valait 4096 par défaut (litellm), réflexion comprise.
        # Retour arrière en une ligne : remplacer l'appel ci-dessous par
        #   "default": GeneralLlm(model="anthropic/claude-opus-5-5", temperature=0.3, timeout=120, allowed_tries=2),
        llms = {
            "default": LlmMesure(
                model="anthropic/claude-opus-5-5",
                thinking={"type": "adaptive"},
                output_config={"effort": args.effort},
                max_tokens=32000,
                timeout=600,
                allowed_tries=2,
                repli_sur_reflexion=False,
            ),
            # Résumé et parseur inchangés (mêmes paramètres que la chaîne de caractères d'avant, que le
            # gabarit convertissait en GeneralLlm(model=...)) ; seule la mesure des jetons s'ajoute.
            "summarizer": LlmMesure(model="anthropic/claude-haiku-5-5"),
            "researcher": LlmMesure(
                model="openrouter/perplexity/sonar",
                temperature=0.1,
                timeout=90,
                allowed_tries=2,
            ),
            "parser": LlmMesure(model="anthropic/claude-haiku-5-5"),
        }
    else:
        llms = {
            "default": GeneralLlm(
                model="openrouter/openai/gpt-5-mini",
                temperature=0.3,
                timeout=90,
                allowed_tries=2,
            ),
            "summarizer": "openrouter/openai/gpt-4.1-mini",
            "researcher": GeneralLlm(
                model="openrouter/perplexity/sonar",
                temperature=0.1,
                timeout=90,
                allowed_tries=2,
            ),
            "parser": "openrouter/openai/gpt-4.1-mini",
        }
    logger.info(
        "Modèles : "
        + (f"Claude (Opus 5.5 effort {args.effort} / Haiku 5.5) + sonar" if use_claude else "OpenRouter (gpt-5-mini / gpt-4.1-mini / sonar)")
        + f", {args.predictions} prévisions par question"
    )
    template_bot = FallTemplateBot2026(
        research_reports_per_question=1,
        predictions_per_research_report=args.predictions,
        use_research_summary_to_forecast=False,
        publish_reports_to_metaculus=publish_to_metaculus,
        folder_to_save_reports_to=None,
        skip_previously_forecasted_questions=True,
        extra_metadata_in_explanation=True,
        llms=llms,
    )

    # Per-mode tournament URL shown in the summary banner footer. These
    # piggyback on the forecasting_tools SDK constants and need updating
    # whenever those rotate seasons.
    TOURNAMENT_URLS = {
        "tournament": "https://www.metaculus.com/tournament/fall-futureeval-2026/",
        "metaculus_cup": "https://www.metaculus.com/tournament/metaculus-cup-fall-2026/",
        "test_questions": "https://www.metaculus.com/tournament/bot-testing-area/",
    }

    # Dispatch on mode. Each branch produces a list of ForecastReport (or
    # exceptions, since return_exceptions=True) which then flows into the
    # summary printers below.
    client = MetaculusClient()
    # AskNews (pré-enregistrement E001 du 17/11/2026) : éteint sauf ASKNEWS_ENABLED=1 et identifiants présents ;
    # Fall FutureEval seulement en production ; zone de test seulement pour un essai sans publication de deux
    # questions au plus. Une ligne d'état au démarrage, quel que soit l'état.
    tournois_asknews, raison_asknews = tournois_autorises(
        run_mode, client.CURRENT_AI_COMPETITION_ID, publish_to_metaculus, args.max_questions
    )
    template_bot.asknews = AskNewsFall(os.environ, tournois_asknews, raison_asknews)
    logger.info(template_bot.asknews.etat_au_demarrage())
    if run_mode == "tournament":
        targets = [("Fall FutureEval 2026", client.CURRENT_AI_COMPETITION_ID)]
        # MiniBench (1 000 $ par cycle) retiré le 06/11/2026 : règle du 05/11 du dépôt augustin-gale, sans
        # crédits gratuits FutureEval ; le cycle ouvert le 02/11 avait coûté environ 16 $ en quatre jours.
        # Réactivable par la variable de dépôt MINIBENCH_ENABLED=1.
        if os.environ.get("MINIBENCH_ENABLED", "").strip() == "1":
            targets.append(("MiniBench", client.CURRENT_MINIBENCH_ID))
        # Market Pulse Challenge 26Q4 (7 500 $, bots explicitement admis et éligibles aux prix,
        # identifiant donné par Metaculus : market-pulse-26q4 ; questions financières, « spot scoring »,
        # fin le 31/12/2026). Activé par la variable de dépôt MARKET_PULSE_ENABLED=1 seulement après le
        # passage à blanc (--only market-pulse-26q4 --no-publish) et la confirmation du sponsor que son
        # compte personnel n'y prévoit pas (règle « une seule entrée, bot ou humain »). Avis
        # risk-compliance du 24/10/2026, consigné dans experiments/E001 du dépôt augustin-gale.
        if os.environ.get("MARKET_PULSE_ENABLED", "").strip() == "1":
            targets.append(("Market Pulse 26Q4", "market-pulse-26q4"))
        if args.only:
            # L'option ne contourne pas le verrou : un tournoi hors de la liste activée ne se traite
            # qu'à blanc (--no-publish), et l'identifiant doit avoir la forme d'un slug ou d'un nombre.
            if not re.fullmatch(r"[a-z0-9-]{1,80}", args.only):
                parser.error("--only : identifiant attendu de la forme slug ou nombre ([a-z0-9-]).")
            if args.only not in {str(t[1]) for t in targets} and publish_to_metaculus:
                parser.error(
                    "--only sur un tournoi non activé exige --no-publish ; "
                    "l'activation d'un tournoi passe par les variables MARKET_PULSE_ENABLED et MINIBENCH_ENABLED."
                )
            targets = [(args.only, args.only)]
        forecast_reports = []
        for label, tournament_id in targets:
            logger.info(f"Tournoi : {label} ({tournament_id})")
            # Repère du tournoi pour AskNews : les tournois passent l'un après l'autre (un asyncio.run chacun),
            # et Market Pulse, reprise de la veille comprise, garde son propre identifiant.
            template_bot.tournoi_en_cours = str(tournament_id)
            if str(tournament_id) == MARKET_PULSE_ID:
                # Market Pulse seulement : passage normal, puis prévision refaite la veille de la notation.
                forecast_reports += asyncio.run(template_bot.forecast_on_tournament_avec_veille(tournament_id))
                continue
            forecast_reports += asyncio.run(
                template_bot.forecast_on_tournament(tournament_id, return_exceptions=True)
            )
    elif run_mode == "metaculus_cup":
        # The Metaculus Cup may be uninitialized near the start of a season
        # (Jan/May/Sep). MetaculusClient.ACX_2025_TOURNAMENT = 32564 and
        # MetaculusClient.AI_2027_TOURNAMENT_ID = "ai-2027" are also valid
        # targets here.
        template_bot.skip_previously_forecasted_questions = False
        forecast_reports = asyncio.run(
            template_bot.forecast_on_tournament(
                client.CURRENT_METACULUS_CUP_ID, return_exceptions=True
            )
        )
    elif run_mode == "test_questions":
        # The bot-testing-area tournament contains all question types and is
        # the recommended target for smoke-testing your bot.
        # https://www.metaculus.com/tournament/bot-testing-area/
        template_bot.skip_previously_forecasted_questions = False
        template_bot.tournoi_en_cours = ZONE_DE_TEST
        if args.max_questions is None:
            forecast_reports = asyncio.run(
                template_bot.forecast_on_tournament(
                    "bot-testing-area", return_exceptions=True
                )
            )
        else:
            # Essai limité : N questions en alternant les types (binaire, numérique, choix multiple, date,
            # puis conditionnelle, quatre fois plus coûteuse), pour mesurer chaque type à moindre frais.
            toutes = client.get_all_open_questions_from_tournament("bot-testing-area")
            ordre = ["BinaryQuestion", "NumericQuestion", "MultipleChoiceQuestion", "DateQuestion", "ConditionalQuestion"]
            par_type: dict[str, list] = {}
            for q in toutes:
                par_type.setdefault(type(q).__name__, []).append(q)
            types = [t for t in ordre if t in par_type] + sorted(t for t in par_type if t not in ordre)
            choisies: list = []
            while len(choisies) < args.max_questions and any(par_type[t] for t in types):
                for t in types:
                    if par_type[t] and len(choisies) < args.max_questions:
                        choisies.append(par_type[t].pop(0))
            logger.info(
                f"Essai limité : {len(choisies)} questions sur {len(toutes)} : "
                + ", ".join(f"{type(q).__name__} {q.page_url}" for q in choisies)
            )
            forecast_reports = asyncio.run(
                template_bot.forecast_questions(choisies, return_exceptions=True)
            )

    journaliser_total_mesure()
    template_bot.forget_successes(forecast_reports)
    template_bot.log_report_summary(forecast_reports)
    print_run_summary_banner(
        forecast_reports,
        will_publish=publish_to_metaculus,
        tournament_url=TOURNAMENT_URLS.get(run_mode),
    )
