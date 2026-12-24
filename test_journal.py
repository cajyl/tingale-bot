"""Tests de ce que le journal public des passages laisse voir (bot_helpers.proteger_journal).

Lancement : python3 -m unittest test_journal
"""

import contextlib
import io
import logging
import os
import subprocess
import sys
import time
import types
import unittest
from unittest import mock

import bot_helpers
from bot_helpers import JournalPublic, masquer, raccourcir

URL = "https://www.metaculus.com/questions/46950"
COMPTE = "user_2abcDEF3ghiJKL4mnoPQR5stuVW"  # inventé, à la forme de ceux d'OpenRouter
TRAIT = "-" * 91


def rapport(url, texte):
    """Un rapport tel que log_report_summary de forecasting-tools l'écrit."""
    return (f"\nURL: {url}\nErrors: []\n<<<<<<<<<<<<<<<<<<<< Summary >>>>>>>>>>>>>>>>>>>>>\n# SUMMARY\n{texte}\n\n"
            f"<<<<<<<<<<<<<<<<<<<< First Rationale >>>>>>>>>>>>>>>>>>>>>\n{TRAIT}\n{texte}\n{TRAIT}\n\n")


def ligne(niveau, message, **options):
    fmt = JournalPublic(logging.Formatter("%(name)s - %(levelname)s - %(message)s"), **options)
    return fmt.format(logging.LogRecord("robot", niveau, "", 0, message, None, None))


class Textes(unittest.TestCase):
    def test_recherche_raisonnement_et_prevision_remplaces_par_leur_taille(self):
        for debut in (f"Found Research for URL {URL}:\n", f"Reasoning for URL {URL}: ", f"Forecasted URL {URL} with prediction: "):
            sortie = ligne(logging.INFO, debut + "SECRET\nsur deux lignes")
            self.assertNotIn("SECRET", sortie)
            self.assertIn(URL, sortie)
            self.assertIn("22 caractères", sortie)

    def test_recapitulatif_garde_les_lignes_utiles(self):
        fin = f"Bot: Robot\n✅ URL: {URL} | Minor Errors: 0\n\nStats for passing reports:\nTotal cost estimated: $0.45\n"
        sortie = raccourcir("\n" + "-" * 100 + "\n" + rapport(URL, "SECRET 0.62") + rapport(URL + "1", "SECRET 0.71") + fin)
        self.assertNotIn("SECRET", sortie)
        self.assertNotIn("0.62", sortie)
        self.assertEqual(sortie.count("Errors: []"), 2)
        self.assertIn(f"URL: {URL}1\n", sortie)
        self.assertTrue(sortie.endswith(fin))

    def test_recapitulatif_de_forme_inattendue_reste_cache(self):
        self.assertNotIn("SECRET", raccourcir("URL: x\n<<<<<<<<<<<<<<<<<<<< Summary >>>>>>>>>>>>>>>>>>>>>\nSECRET sans fin connue"))

    def test_lignes_de_suivi_intactes(self):
        for message in (f"MESURE question={URL} statut=ok cout_usd=0.2281 | detail", "MESURE TOTAL questions=1",
                        f"ASKNEWS question={URL} statut=ok", "VEILLE lue post=1", "Tournoi : Fall (33121)"):
            self.assertEqual(ligne(logging.INFO, message), "robot - INFO - " + message)

    def test_erreurs_et_avertissements_gardent_leur_texte(self):
        """L'échec d'un parseur s'explique avec la réponse complète du modèle : on ne la coupe pas."""
        message = f"Reasoning for URL {URL}: réponse complète que le parseur n'a pas su lire"
        for niveau in (logging.WARNING, logging.ERROR):
            self.assertIn(message, ligne(niveau, message))

    def test_zone_de_test_garde_ses_textes(self):
        sortie = ligne(logging.INFO, f"Reasoning for URL {URL}: texte entier {COMPTE}", textes_entiers=True)
        self.assertIn("texte entier", sortie)
        self.assertNotIn(COMPTE, sortie)


class Masque(unittest.TestCase):
    def test_identifiant_de_compte(self):
        sortie = masquer('{"error":"limite","user_id":"%s"} user_forecasts' % COMPTE)
        self.assertEqual(sortie, '{"error":"limite","user_id":"user_***"} user_forecasts')

    def test_commandes_de_github_cassees_partout(self):
        for texte in ("::error::x", "titre\n::set-output name=a::b", "titre\r\n  ::add-mask::x", "::::warning::x"):
            for morceau in masquer(texte).splitlines():
                self.assertFalse(morceau.lstrip().startswith("::"), morceau)
        self.assertNotIn("##[", masquer("a ##[error]b"))
        self.assertEqual(masquer("a::b"), "a::b")

    def test_banniere_finale(self):
        faux = types.ModuleType("forecasting_tools")
        faux.ForecastReport = type("ForecastReport", (), {})
        with mock.patch.dict(sys.modules, {"forecasting_tools": faux}), contextlib.redirect_stdout(io.StringIO()) as sortie:
            bot_helpers.print_run_summary_banner([ValueError(f"refus {COMPTE}\n::error::x")], will_publish=True)
        self.assertIn("ValueError: refus user_***", sortie.getvalue())
        self.assertNotIn("\n::", sortie.getvalue())


class Solidite(unittest.TestCase):
    def test_un_filtre_casse_laisse_passer_la_ligne_masquee(self):
        with mock.patch.object(bot_helpers, "raccourcir", side_effect=RuntimeError):
            self.assertEqual(ligne(logging.INFO, f"message {COMPTE}"), "robot - INFO - message user_***")

    def test_un_texte_bizarre_ne_bloque_pas_le_passage(self):
        """Le filtre tourne pendant les prévisions : son temps doit rester proportionnel à la longueur du texte."""
        for texte in ("\n" * 20000, "<" * 100000, "<" * 20 + " Summary " + ">" * 20 + "\n" * 20000 + "x"):
            debut = time.process_time()
            ligne(logging.INFO, texte)
            self.assertLess(time.process_time() - debut, 1)

    def test_un_masque_casse_laisse_passer_la_ligne(self):
        with mock.patch.object(bot_helpers, "masquer", side_effect=RuntimeError):
            self.assertEqual(ligne(logging.INFO, "message"), "robot - INFO - message")

    def test_dans_un_vrai_programme(self):
        """Journal, trace d'une erreur journalisée et trace finale : masqués ; le passage échoue comme avant (code 1)."""
        code = (
            "import logging\n"
            "from bot_helpers import proteger_journal\n"
            "logging.basicConfig(level=logging.INFO, format='%(levelname)s - %(message)s')\n"
            "proteger_journal()\n"
            f"logging.info('Reasoning for URL {URL}: SECRET')\n"
            f"try:\n    raise ValueError('{COMPTE}')\nexcept ValueError:\n    logging.exception('échec')\n"
            f"raise RuntimeError('fin {COMPTE}')\n")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30,
                           cwd=os.path.dirname(os.path.abspath(__file__)), env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("SECRET", r.stderr)
        self.assertNotIn(COMPTE, r.stdout + r.stderr)
        self.assertIn("ValueError: user_***", r.stderr)
        self.assertIn("RuntimeError: fin user_***", r.stderr)


if __name__ == "__main__":
    unittest.main()
