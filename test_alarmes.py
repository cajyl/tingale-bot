"""Tests des alarmes du relevé quotidien (aucun appel réseau, données réelles de décembre 2026 figées).

Lancement : python3 -m unittest test_alarmes
"""

import contextlib
import io
import os
import tempfile
import unittest
import urllib.error
from datetime import timedelta
from unittest import mock

import alarmes
from alarmes import controle_abandons, en_date, etat_des_passages, texte_sur

# Copie figée de state/attempts.json au 14/12/2026 (le vrai fichier s'efface au bout de 30 jours). Seule la date
# de la clé « veille: » est avancée au 14/12, pour vérifier qu'elle est écartée par son nom et non par sa date.
ESSAIS_14_12 = {
    "46007": {"attempts": 2, "last": "2026-12-14T17:24:34+00:00"},
    "46008": {"attempts": 2, "last": "2026-12-14T17:24:25+00:00"},
    "46010": {"attempts": 2, "last": "2026-12-14T16:23:40+00:00"},
    "46011": {"attempts": 2, "last": "2026-12-14T17:24:15+00:00"},
    "46012": {"attempts": 2, "last": "2026-12-14T17:24:07+00:00"},
    "46013": {"attempts": 2, "last": "2026-12-14T17:23:58+00:00"},
    "46014": {"attempts": 2, "last": "2026-12-14T17:23:50+00:00"},
    "46015": {"attempts": 2, "last": "2026-12-14T17:23:45+00:00"},
    "46948": {"attempts": 2, "last": "2026-12-14T12:36:32+00:00"},
    "veille:46204": {"attempts": 2, "last": "2026-12-14T04:30:36.150279+00:00"},
}
ABANDONNEES = ["46007", "46008", "46010", "46011", "46012", "46013", "46014", "46015", "46948"]
RELEVE_13, RELEVE_14, RELEVE_15 = (en_date(t) for t in (
    "2026-12-13T21:18:07Z", "2026-12-14T21:23:52Z", "2026-12-15T01:21:53Z"))


def passage(quand, conclusion="success", statut="completed"):
    return {"created_at": quand.strftime("%Y-%m-%dT%H:%M:%SZ"), "status": statut, "conclusion": conclusion}


def cadence(debut, fin, sauf=()):
    """Un passage réussi toutes les 20 minutes, sauf ceux dont l'heure tombe dans `sauf` (échecs)."""
    t, sortie = en_date(debut), []
    while t < en_date(fin):
        sortie.append(passage(t, "failure" if t.strftime("%d %H:%M") in sauf else "success"))
        t += timedelta(minutes=20)
    return sortie


def muet(fonction, *args, **kwargs):
    with contextlib.redirect_stdout(io.StringIO()) as sortie:
        valeur = fonction(*args, **kwargs)
    return valeur, sortie.getvalue()


class Abandons(unittest.TestCase):
    def test_14_decembre_cite_les_neuf_questions(self):
        raisons, _ = muet(controle_abandons, RELEVE_13, ESSAIS_14_12)
        self.assertEqual(len(raisons), 1)
        for post in ABANDONNEES:
            self.assertIn(post, raisons[0])
        self.assertNotIn("veille", raisons[0])
        self.assertNotIn("46204", raisons[0])

    def test_pas_de_repetition_au_releve_suivant(self):
        self.assertEqual(muet(controle_abandons, RELEVE_14, ESSAIS_14_12)[0], [])

    def test_un_seul_essai_ne_sonne_pas(self):
        essais = {"47000": {"attempts": 1, "last": "2026-12-23T16:58:40+00:00"}}
        self.assertEqual(muet(controle_abandons, en_date("2026-12-23T13:33:12Z"), essais)[0], [])

    def test_abandon_enregistre_pendant_le_releve_precedent(self):
        essais = {"47000": {"attempts": 2, "last": "2026-12-14T21:20:00+00:00"}}
        self.assertEqual(len(muet(controle_abandons, RELEVE_14, essais)[0]), 1)


class Passages(unittest.TestCase):
    def test_8_decembre_arret_et_passage_bloque(self):
        start, now = en_date("2026-12-07T19:02:05Z"), en_date("2026-12-08T18:04:12Z")
        runs = cadence("2026-12-06T00:03:25Z", "2026-12-07T19:20:00Z")
        runs += [passage(en_date("2026-12-07T19:23:28Z"), None, "queued"),
                 passage(en_date("2026-12-08T04:59:17Z")), passage(en_date("2026-12-08T16:38:14Z"))]
        _, trou, bloques = etat_des_passages(runs, start, now)
        self.assertGreater(trou, alarmes.TROU_MAX)
        self.assertAlmostEqual(trou.total_seconds() / 3600, 11.6, delta=0.1)
        self.assertEqual(bloques, 1)
        # Le même passage, encore en file le lendemain, n'est pas signalé une seconde fois.
        self.assertEqual(etat_des_passages(runs, now, en_date("2026-12-09T20:35:17Z"))[2], 0)

    def test_arret_en_cours_sans_aucun_succes(self):
        start, now = en_date("2026-12-07T19:00:00Z"), en_date("2026-12-08T19:00:00Z")
        reussis, trou, _ = etat_des_passages([], start, now)
        self.assertEqual(reussis, 0)
        self.assertGreaterEqual(trou, timedelta(hours=24))

    def test_arret_plus_long_que_l_intervalle_entre_deux_releves(self):
        """Le trou commencé avant le dernier relevé est mesuré en entier."""
        runs = [passage(en_date("2026-12-07T10:00:00Z"))]
        _, trou, _ = etat_des_passages(runs, en_date("2026-12-08T09:00:00Z"), en_date("2026-12-08T10:00:00Z"))
        self.assertEqual(trou, timedelta(hours=24))

    def test_23_decembre_et_jour_normal_ne_sonnent_pas(self):
        for sauf in (("23 00:15", "23 16:55"), ()):
            runs = cadence("2026-12-21T00:15:00Z", "2026-12-24T07:00:00Z", sauf)
            for start, now in (("2026-12-22T13:50:27Z", "2026-12-23T13:33:12Z"),
                               ("2026-12-23T13:33:12Z", "2026-12-24T07:00:00Z")):
                _, trou, bloques = etat_des_passages(runs, en_date(start), en_date(now))
                self.assertLess(trou, alarmes.TROU_MAX)
                self.assertEqual(bloques, 0)

    def test_robot_eteint_a_la_main_ne_sonne_pas(self):
        with mock.patch.object(alarmes, "github", return_value={"state": "disabled_manually"}):
            self.assertEqual(muet(alarmes.controle_passages, "j", RELEVE_13, RELEVE_14)[0], [])

    def test_long_silence_du_releve_ne_fait_pas_un_faux_arret(self):
        """GitHub plafonne à 1 000 passages : ceux qu'on ne lit pas ne doivent pas passer pour un trou."""
        now = en_date("2026-12-24T07:00:00Z")
        recents = list(reversed(cadence("2026-12-04T00:00:00Z", "2026-12-24T07:00:00Z")))[:1000]

        def github(path, token, params=None):
            if not params:
                return {"state": "active"}
            lus = [r for r in recents if r["created_at"] >= params["created"][2:]]
            return {"workflow_runs": lus[(params["page"] - 1) * 100:params["page"] * 100]}

        with mock.patch.object(alarmes, "github", github):
            self.assertEqual(muet(alarmes.controle_passages, "j", en_date("2026-12-07T19:02:05Z"), now)[0], [])

    def test_lecture_des_passages_et_phrase(self):
        def github(path, token, params=None):
            return {"workflow_runs": []} if params else {"state": "active"}

        with mock.patch.object(alarmes, "github", github):
            raisons, _ = muet(alarmes.controle_passages, "j", RELEVE_13, RELEVE_14)
        self.assertEqual(len(raisons), 1)
        self.assertIn("n'a pas tourné", raisons[0])


def sous_question(post, question, fermeture, prevue, statut="closed"):
    return {"id": post, "question": question, "close_dt": fermeture, "prevue": prevue, "status": statut}


class Couverture(unittest.TestCase):
    def test_market_pulse_sous_question_par_sous_question(self):
        """Le groupe 46007 a une ancienne sous-question prévue ; la nouvelle, manquée, est signalée."""
        subs = [sous_question(46007, 46202, "2026-11-09 04:00", True),
                sous_question(46007, 46205, "2026-12-21 04:00", False),
                sous_question(46008, 46211, "2026-12-21 04:00", True)]
        with mock.patch.object(alarmes, "sous_questions", return_value=subs):
            raisons, _ = muet(alarmes.controle_market_pulse, "j", "2026-12-20 11:56")
        self.assertEqual(len(raisons), 1)
        self.assertIn("1 question(s) de Market Pulse", raisons[0])
        self.assertIn("46007", raisons[0])
        self.assertNotIn("46008", raisons[0])

    def test_market_pulse_illisible_n_est_pas_silencieux(self):
        with mock.patch.object(alarmes, "sous_questions", return_value=None):
            raisons, _ = muet(alarmes.controler, "questions de Market Pulse", alarmes.controle_market_pulse, "j", "2026-12-20 11:56")
        self.assertEqual(raisons, ["contrôle impossible : questions de Market Pulse"])

    def test_fall_ignore_les_annonces(self):
        def list_posts(token, tournoi, statuts, forecaster_id=None):
            if forecaster_id:
                return [{"id": 1, "kind": "question:binary", "close_dt": "2026-12-14 15:00"}]
            return [{"id": 1, "kind": "question:binary", "close_dt": "2026-12-14 15:00"},
                    {"id": 46948, "kind": "question:discrete", "close_dt": "2026-12-14 15:00"},
                    {"id": 45615, "kind": "carnet", "close_dt": "2026-12-14 15:00"}]

        with mock.patch.object(alarmes, "list_posts", list_posts), mock.patch.object(alarmes, "api", return_value={"id": 7}):
            raisons, _ = muet(alarmes.controle_fall, "j", "2026-12-13 21:18")
        self.assertIn("1 question(s) de Fall", raisons[0])
        self.assertIn("46948", raisons[0])
        self.assertNotIn("45615", raisons[0])


class Sortie(unittest.TestCase):
    def lancer(self, jeton="j", **remplacements):
        """main() avec des contrôles remplacés ; renvoie (code, contenu de GITHUB_OUTPUT, journal)."""
        with tempfile.TemporaryDirectory() as dossier:
            sortie = os.path.join(dossier, "sortie")
            env = {"GITHUB_OUTPUT": sortie, "GH_TOKEN": "j", "METACULUS_TOKEN": jeton, "OPENROUTER_API_KEY": "j",
                   "DERNIER_RELEVE": "2026-12-13T21:18:07Z", "ESSAI_ALERTE": ""}
            controles = {nom: (lambda *a: []) for nom in ("controle_passages", "controle_abandons", "controle_fall",
                                                          "controle_market_pulse", "controle_solde")}
            controles.update(remplacements)
            with mock.patch.dict(os.environ, env), mock.patch.multiple(alarmes, **controles):
                code, journal = muet(alarmes.main)
            with open(sortie, encoding="utf-8") as f:
                return code, f.read(), journal

    def test_jour_normal(self):
        code, sortie, _ = self.lancer()
        self.assertEqual(code, 0)
        self.assertIn("alerte=false", sortie)

    def test_un_controle_qui_casse_n_arrete_pas_les_autres(self):
        def casse(*args):
            raise urllib.error.HTTPError("https://exemple.invalid/secret", 503, "secret", None, None)

        code, sortie, journal = self.lancer(controle_passages=casse, controle_solde=lambda k: ["solde bas"])
        self.assertEqual(code, 0)
        self.assertIn("alerte=true", sortie)
        self.assertIn("contrôle impossible : passages du robot", sortie)
        self.assertIn("solde bas", sortie)
        self.assertNotIn("secret", sortie + journal)

    def test_solde_bas_ou_illisible_alerte(self):
        for solde, attendu in ((6.12, []), (1.5, ["solde OpenRouter 1.50 $, sous 2.00 $"]),
                               (None, ["contrôle impossible : solde OpenRouter"])):
            with mock.patch.object(alarmes, "solde_openrouter", return_value=solde):
                self.assertEqual(muet(alarmes.controle_solde, "j")[0], attendu)

    def test_jeton_metaculus_absent_alerte(self):
        """Le workflow de prévision s'arrête alors sans échec : aucun autre contrôle ne le verrait."""
        code, sortie, _ = self.lancer(jeton="")
        self.assertEqual(code, 1)
        self.assertIn("jeton Metaculus absent", sortie)

    def test_fall_illisible_alerte_et_garde_la_fenetre_ouverte(self):
        def casse(*args):
            raise ValueError("illisible")

        code, sortie, _ = self.lancer(controle_fall=casse)
        self.assertEqual(code, 1)  # le relevé suivant repart du dernier relevé réussi
        self.assertIn("alerte=true", sortie)

    def test_phrase_du_14_decembre(self):
        code, sortie, _ = self.lancer(controle_abandons=lambda s: controle_abandons(s, ESSAIS_14_12))
        texte = sortie.split("texte=")[1].strip()
        for post in ABANDONNEES:
            self.assertIn(post, texte)
        self.assertLessEqual(len(texte), 500)

    def test_texte_borne_et_sans_caractere_dangereux(self):
        texte = texte_sur(["`rm -rf` ::set-output\n$(x) \"y\" <b>"] + ["question abandonnée"] * 60)
        self.assertLessEqual(len(texte), 500)
        self.assertNotRegex(texte, r"[`<>\"\n]")
        self.assertTrue(texte.endswith("(suite dans le passage)"))


if __name__ == "__main__":
    unittest.main()
