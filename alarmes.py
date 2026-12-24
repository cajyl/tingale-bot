#!/usr/bin/env python3
"""Alarmes du relevé quotidien. Lecture seule : rien n'est publié, aucun fichier n'est gardé.

Ce qui sonne :
    1. l'arrêt du robot : plus de 3 heures sans passage réussi (une question de Fall ne reste ouverte que
       3 heures), ou un passage bloqué dans la file de GitHub ;
    2. les questions que le robot a abandonnées après deux essais ratés (state/attempts.json) ;
    3. les questions de Fall fermées sans prévision du robot ;
    4. les sous-questions de Market Pulse fermées sans prévision du robot ;
    5. le solde de la clé OpenRouter.
Chaque contrôle est indépendant : s'il casse, les autres se font quand même et l'alerte dit lequel manque.

Le dépôt est public, donc le journal aussi : on n'écrit que des nombres et des identifiants de questions.
Une question abandonnée peut être encore ouverte ; son identifiant est déjà public dans state/attempts.json.
Jamais la clé, jamais un autre champ de la réponse d'OpenRouter, jamais un titre ni une prévision.

Sortie pour le job suivant (GITHUB_OUTPUT) : `alerte` (true ou false) et `texte`, une phrase
courte faite de chiffres et de libellés fixes. Le job qui écrit l'issue ne reçoit que cela.

Usage (variables d'environnement) :
    METACULUS_TOKEN      jeton du compte bot (obligatoire pour la partie Metaculus)
    OPENROUTER_API_KEY   clé du bot (facultative ; sans elle, pas de contrôle du solde)
    GH_TOKEN             jeton GitHub du job, lecture des passages (facultatif ; sans lui, pas de contrôle d'arrêt)
    DERNIER_RELEVE       instant du dernier relevé réussi, ISO 8601 UTC (facultatif ; 24 h sinon)
    FALL_TOURNAMENT      identifiant du tournoi Fall (facultatif, 33121 par défaut)
    MARKET_PULSE         identifiant de Market Pulse (facultatif, market-pulse-26q4 par défaut)
    SEUIL_OPENROUTER     solde en dollars sous lequel on alerte (facultatif, 2 par défaut)
    ESSAI_ALERTE         « true » force l'alerte, pour essayer le job qui écrit l'issue
"""

import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from score import CARNET, api, list_posts, sous_questions  # noqa: E402

FALL = os.environ.get("FALL_TOURNAMENT", "33121")
MARKET_PULSE = os.environ.get("MARKET_PULSE", "market-pulse-26q4")
SEUIL = float(os.environ.get("SEUIL_OPENROUTER", "2") or 2)

DEPOT = os.environ.get("GITHUB_REPOSITORY", "cajyl/tingale-bot")
WORKFLOW = "run_bot_on_tournament.yaml"
TROU_MAX = timedelta(hours=3)     # durée d'ouverture d'une question de Fall
ATTENTE_MAX = timedelta(hours=2)  # un passage dure quelques minutes et se coupe à 60
RECUL = timedelta(hours=48)       # on lit les passages un peu avant le dernier relevé, pour mesurer un trou en entier

ESSAIS = Path(__file__).resolve().parent / "state" / "attempts.json"
ESSAIS_MAX = 2  # MAX_ATTEMPTS de main.py : au-delà, le robot ignore la question
# Un passage enregistre le compteur à sa fin : sans cette marge, un abandon noté pendant le relevé précédent
# ne serait jamais signalé. Mieux vaut le dire deux fois que pas du tout.
MARGE_ESSAIS = timedelta(hours=1)


def solde_openrouter(key):
    """Champ limit_remaining de GET /api/v1/key, ou None. En cas d'erreur, seul le code HTTP est
    écrit (le corps de la réponse peut contenir des informations sur la clé)."""
    req = urllib.request.Request("https://openrouter.ai/api/v1/key", headers={
        "Authorization": f"Bearer {key}",
        "User-Agent": "tingale-bot/alarmes (github.com/cajyl/tingale-bot)",
    })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        print(f"OpenRouter : HTTP {e.code}")
        return None
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        print(f"OpenRouter : lecture impossible ({type(e).__name__})")
        return None
    value = (data.get("data") or {}).get("limit_remaining") if isinstance(data, dict) else None
    return float(value) if isinstance(value, (int, float)) else None


def depuis():
    """Début de la fenêtre : dernier relevé réussi, sinon il y a 24 heures."""
    raw = os.environ.get("DERNIER_RELEVE", "").strip()
    if re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d)?Z", raw):
        return datetime.strptime(raw[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - timedelta(hours=24)


def en_date(texte):
    """Datetime UTC depuis une chaîne ISO 8601."""
    d = datetime.fromisoformat(str(texte).replace("Z", "+00:00"))
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def liste(ids, maximum=10):
    ids = [str(i) for i in ids]
    return ", ".join(ids[:maximum]) + (f" et {len(ids) - maximum} autres" if len(ids) > maximum else "")


def github(path, token, params=None):
    """GET sur l'API de GitHub, pour ce dépôt."""
    url = f"https://api.github.com/repos/{DEPOT}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "User-Agent": "tingale-bot/alarmes (github.com/cajyl/tingale-bot)",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def etat_des_passages(runs, start, now):
    """Fonction pure : (passages réussis sur 24 h, plus long trou en heures, passages bloqués).

    Le trou est le plus long temps sans passage réussi qui se termine après `start` ou qui dure encore. Un
    passage est « bloqué » s'il a dépassé ATTENTE_MAX sans se terminer depuis le dernier relevé : celui du
    07/12/2026, encore en file le 24/12, n'est ainsi signalé qu'une fois."""
    reussis = sorted(en_date(r["created_at"]) for r in runs if r.get("conclusion") == "success")
    bornes = reussis + [now]
    if not reussis or reussis[0] > start:
        bornes.insert(0, start - RECUL)  # aucun succès plus ancien parmi les passages lus : trou d'au moins cette durée
    trou = max(b - a for a, b in zip(bornes, bornes[1:]) if b > start)
    bloques = sum(1 for r in runs if r.get("status") != "completed"
                  and start < en_date(r["created_at"]) + ATTENTE_MAX <= now)
    return sum(1 for d in reussis if d > now - timedelta(hours=24)), trou, bloques


def controle_passages(token, start, now):
    # Éteint à la main dans GitHub : c'est voulu, on ne sonne pas tous les jours pour ça.
    if github(f"/actions/workflows/{WORKFLOW}", token).get("state") == "disabled_manually":
        print("Passages : robot éteint à la main dans GitHub, arrêt non contrôlé")
        return []
    # GitHub ne rend que les 1 000 passages les plus récents (13 jours) : au-delà d'une semaine sans relevé, on
    # ne remonte pas plus loin, sinon les passages non lus compteraient comme un arrêt.
    start = max(start, now - timedelta(days=7))
    runs, page = [], 1
    while page <= 10:  # 100 passages par page, 75 par jour en temps normal
        lot = github(f"/actions/workflows/{WORKFLOW}/runs", token, {
            "branch": "main", "per_page": 100, "page": page,
            "created": f">={(start - RECUL).strftime('%Y-%m-%dT%H:%M:%SZ')}"}).get("workflow_runs") or []
        runs += lot
        if len(lot) < 100:
            break
        page += 1
    reussis, trou, bloques = etat_des_passages(runs, start, now)
    heures = trou.total_seconds() / 3600
    print(f"Passages : {reussis} réussis sur 24 h, plus long trou {heures:.1f} h (alerte au-delà de "
          f"{TROU_MAX.total_seconds() / 3600:.0f} h), {bloques} bloqué(s)")
    raisons = []
    if trou > TROU_MAX:
        raisons.append(f"le robot n'a pas tourné pendant {heures:.1f} h de suite ({reussis} passages réussis sur 24 h, "
                       "environ 72 attendus)")
    if bloques:
        raisons.append(f"{bloques} passage(s) bloqué(s) depuis plus de 2 h chez GitHub")
    return raisons


def controle_abandons(start, essais=None):
    """Questions abandonnées par le garde-fou de main.py depuis le dernier relevé. Les clés « veille: » sont le
    plafond des prévisions refaites de Market Pulse, pas des échecs."""
    if essais is None:
        essais = json.loads(ESSAIS.read_text(encoding="utf-8")) if ESSAIS.exists() else {}
    posts = sorted(k for k, v in essais.items() if not k.startswith("veille:")
                   and v.get("attempts", 0) >= ESSAIS_MAX and en_date(v["last"]) > start - MARGE_ESSAIS)
    print(f"Abandons : {len(posts)} question(s) abandonnée(s) après {ESSAIS_MAX} essais ratés depuis le dernier relevé")
    if not posts:
        return []
    print("  abandonnées : " + ", ".join(posts))
    return [f"{len(posts)} question(s) abandonnée(s) après {ESSAIS_MAX} essais ratés (posts {liste(posts)})"]


def bilan_manquees(nom, fermees, borne):
    """Raison d'alerte pour des questions fermées depuis `borne`, chacune avec `prevue`."""
    recentes = [p for p in fermees if p["close_dt"] >= borne]
    manquees = sorted({p["id"] for p in recentes if not p["prevue"]})
    print(f"{nom} : {len(recentes)} questions fermées depuis {borne} UTC, dont "
          f"{sum(1 for p in recentes if not p['prevue'])} sans prévision du robot")
    if not manquees:
        return []
    print("  sans prévision : " + ", ".join(str(i) for i in manquees))
    return [f"{len(manquees)} question(s) de {nom} fermée(s) sans prévision depuis {borne} UTC (posts {liste(manquees)})"]


def controle_fall(token, borne):
    my_id = api("/users/me/", token=token)["id"]
    fermees = [p for p in list_posts(token, FALL, ["closed", "resolved"]) if p["kind"] != CARNET]
    prevues = {p["id"] for p in list_posts(token, FALL, ["closed", "resolved"], forecaster_id=my_id)}
    return bilan_manquees("Fall", [{**p, "prevue": p["id"] in prevues} for p in fermees], borne)


def controle_market_pulse(token, borne):
    """Sous-question par sous-question : la page d'un groupe passe pour prévue dès qu'une seule l'a été."""
    subs = sous_questions(token, MARKET_PULSE)
    if subs is None:
        raise ValueError("sous-questions illisibles")
    return bilan_manquees("Market Pulse", [q for q in subs if q["status"] in ("closed", "resolved")], borne)


def controle_solde(key):
    solde = solde_openrouter(key)
    if solde is None:
        print("Solde OpenRouter : non lu")
        return ["contrôle impossible : solde OpenRouter"]
    print(f"Solde OpenRouter : {solde:.2f} $ (seuil d'alerte {SEUIL:.2f} $)")
    return [f"solde OpenRouter {solde:.2f} $, sous {SEUIL:.2f} $"] if solde < SEUIL else []


def controler(nom, fonction, *args):
    """Lance un contrôle. S'il casse, les autres continuent, et l'alerte dit qu'il n'a pas pu se faire : une
    alarme aveugle ne doit pas passer pour « tout va bien ». Seul le type de l'erreur est écrit."""
    try:
        return fonction(*args)
    except Exception as e:
        detail = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else type(e).__name__
        print(f"{nom} : contrôle impossible ({detail})")
        return [f"contrôle impossible : {nom}"]


def texte_sur(raisons):
    """Une seule ligne de 500 caractères au plus, faite de caractères sûrs. Le texte ne contient que des
    chiffres et des libellés fixes ; on le borne quand même avant de le transmettre au job qui écrit l'issue."""
    texte = re.sub(r"[^0-9A-Za-zÀ-ÿ $.,;:()'/_-]", " ", " ; ".join(raisons))
    if len(texte) > 500:
        texte = texte[:470].rsplit(" ", 1)[0] + " (suite dans le passage)"
    return texte


def main():
    raisons = []
    start, now = depuis(), datetime.now(timezone.utc)
    borne = start.strftime("%Y-%m-%d %H:%M")

    # Du plus grave au moins grave : si la phrase est coupée, c'est la fin qui manque.
    gh_token = os.environ.get("GH_TOKEN", "").strip()
    if gh_token:
        raisons += controler("passages du robot", controle_passages, gh_token, start, now)
    else:
        print("GH_TOKEN absent : arrêt du robot non contrôlé.")
    raisons += controler("questions abandonnées", controle_abandons, start)

    fall_lu = True
    token = os.environ.get("METACULUS_TOKEN", "").strip()
    if token:
        fall = controler("questions de Fall", controle_fall, token, borne)
        fall_lu = not any(r.startswith("contrôle impossible") for r in fall)
        raisons += fall + controler("questions de Market Pulse", controle_market_pulse, token, borne)
    else:
        # Sans ce jeton, le robot s'arrête aussi, mais ses passages restent verts : seule cette alerte le dit.
        print("METACULUS_TOKEN manquant : couverture non contrôlée.")
        raisons.append("contrôle impossible : jeton Metaculus absent, le robot ne peut pas prévoir")
        fall_lu = False

    key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if key:
        raisons += controler("solde OpenRouter", controle_solde, key)
    else:
        print("OPENROUTER_API_KEY absente : solde non contrôlé.")

    if os.environ.get("ESSAI_ALERTE", "").strip().lower() == "true":
        raisons.append("essai de l'alarme, rien à faire")

    print("Alerte : " + ("oui" if raisons else "non"))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"alerte={'true' if raisons else 'false'}\n")
            f.write(f"texte={texte_sur(raisons)}\n")
    # Fall non lu : le relevé finit en échec, comme avant, pour que le suivant reparte du dernier relevé réussi
    # et contrôle aussi cette période.
    return 0 if fall_lu else 1


if __name__ == "__main__":
    sys.exit(main())
