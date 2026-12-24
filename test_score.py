"""Tests du relevé de score : annonces écartées, sous-questions comptées une par une (aucun appel réseau).

Lancement : python3 -m unittest test_score
"""

import contextlib
import io
import os
import unittest
import urllib.error
from unittest import mock

import score


def question(ident, statut="open", ouverture="2026-12-14T12:00:00Z", fermeture="2026-12-14T15:00:00Z"):
    return {"id": ident, "title": f"Question {ident}", "status": statut, "open_time": ouverture,
            "scheduled_close_time": fermeture, "question": {"id": ident + 1000, "type": "binary"}}


def sous(ident, statut, prevue, ouverture="2026-12-14T17:00:00Z"):
    q = {"id": ident, "type": "numeric", "status": statut, "open_time": ouverture,
         "scheduled_close_time": "2026-12-21T04:00:00Z", "my_forecasts": {"history": [], "latest": None, "score_data": {}}}
    if prevue:
        q["my_forecasts"]["latest"] = {"start_time": 1.0}
    return q


ANNONCE = {"id": 45615, "title": "Announcing the tournament", "status": "open", "published_at": "2026-12-01T00:00:00Z",
           "notebook": {"id": 1}}


class FauxMetaculus:
    """Répond à score.api comme Metaculus : tri par statut de page, et « prévue » au niveau de la page."""

    def __init__(self, posts, prevus=()):
        self.posts, self.prevus, self.appels = posts, set(prevus), []

    def __call__(self, path, params=None, token=None):
        self.appels.append((path, params))
        if path == "/users/me/":
            return {"id": 7, "username": "robot"}
        if path == "/posts/":
            choix = [p for p in self.posts if p["status"] in params["statuses"]
                     and ("forecaster_id" not in params or p["id"] in self.prevus)]
            if params["with_cp"] == "false":  # comme la vraie API : pas de my_forecasts sans with_cp=true
                choix = [{**p, "group_of_questions": {"questions": [
                    {k: v for k, v in q.items() if k != "my_forecasts"} for q in p["group_of_questions"]["questions"]]}}
                    if p.get("group_of_questions") else p for p in choix]
            return {"results": choix, "next": None}
        if path.startswith("/leaderboards/project/"):
            return {"score_type": "spot_peer_tournament", "entries": [
                {"user": {"id": 7, "username": "robot"}, "rank": 1, "score": 2.0, "contribution_count": 1, "prize": 0}]}
        raise urllib.error.HTTPError(path, 404, "absent", None, None)


def releve(posts, prevus=(), tournoi="33121:Fall"):
    faux = FauxMetaculus(posts, prevus)
    env = {"METACULUS_TOKEN": "j", "TOURNAMENTS": tournoi, "GITHUB_STEP_SUMMARY": ""}
    with mock.patch.object(score, "api", faux), mock.patch.dict(os.environ, env), \
            contextlib.redirect_stdout(io.StringIO()) as sortie:
        code = score.main()
    return code, sortie.getvalue(), faux


class Annonces(unittest.TestCase):
    def test_une_annonce_n_est_pas_une_question_manquee(self):
        code, texte, faux = releve([ANNONCE, question(1)], prevus=[1])
        self.assertEqual(code, 0)
        self.assertIn("Fall : 1 questions, 1 prévues par le bot, rang 1/1, score 2.00", texte)
        self.assertIn("couverture : 1 ouvertes, 1 prévues, 0 non prévues", texte)
        self.assertNotIn("45615", texte)
        # Fall n'a pas de groupe : aucun appel de plus qu'avant.
        self.assertEqual(sum(1 for p, _ in faux.appels if p == "/posts/"), 3)

    def test_une_vraie_absence_reste_signalee(self):
        _, texte, _ = releve([ANNONCE, question(1), question(2)], prevus=[1])
        self.assertIn("couverture : 2 ouvertes, 1 prévues, 1 non prévues", texte)
        self.assertIn("non prévue : 2 ", texte)


class SousQuestions(unittest.TestCase):
    GROUPE = {"id": 46007, "title": "Groupe", "status": "open", "open_time": "2026-10-07T20:00:00Z",
              "group_of_questions": {"questions": [
                  sous(46202, "closed", True, "2026-11-02T17:00:00Z"),
                  sous(46205, "open", False),
                  sous(46206, "upcoming", False, "2026-12-28T17:00:00Z")]}}

    def test_groupe_dont_seule_l_ancienne_sous_question_est_prevue(self):
        _, texte, _ = releve([self.GROUPE], prevus=[46007], tournoi="42:Market Pulse")
        self.assertIn("couverture : 1 ouvertes, 0 prévues, 1 non prévues ; ouvertes depuis le 2026-10-20 : 2, dont 1 prévues", texte)
        self.assertIn("non prévue : 46007", texte)
        self.assertNotIn("coût cumulé", texte)

    def test_champ_absent_partout_veut_dire_illisible(self):
        nue = {k: v for k, v in sous(46205, "open", False).items() if k != "my_forecasts"}
        faux = FauxMetaculus([{**self.GROUPE, "group_of_questions": {"questions": [nue]}}])
        with mock.patch.object(score, "api", faux), contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(score.sous_questions("j", "42"))

    def test_erreur_http_ne_casse_pas_le_releve(self):
        def api(path, params=None, token=None):
            raise urllib.error.HTTPError(path, 429, "trop", None, None)

        with mock.patch.object(score, "api", api), contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(score.sous_questions("j", "42"))


class Cout(unittest.TestCase):
    def test_cout_cumule_estime(self):
        posts = [{"open": "2026-11-19"}] + [{"open": "2026-11-20"}] * 122
        self.assertIn("122 questions x 0.28 $ = 34 $", score.ligne_cout(posts))


if __name__ == "__main__":
    unittest.main()
