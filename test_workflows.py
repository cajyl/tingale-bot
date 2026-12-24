"""Contrôles des fichiers de .github/workflows, lus comme du texte (aucun appel réseau).

Une action appelée par une étiquette (« @v4 ») peut changer sans prévenir, juste avant l'étape qui reçoit les
clés du robot : chacune est figée sur un commit complet, sa version en commentaire. Pour en changer, vérifier le
commit avec `gh api repos/<auteur>/<action>/commits/<version> --jq .sha`. À relire deux fois par an.

Lancement : python3 -m unittest test_workflows
"""

import re
import unittest
from pathlib import Path

WORKFLOWS = {p.name: p.read_text(encoding="utf-8")
             for p in sorted((Path(__file__).resolve().parent / ".github" / "workflows").glob("*.y*ml"))}


class Workflows(unittest.TestCase):
    def test_actions_figees_sur_un_commit(self):
        vues = 0
        for nom, texte in WORKFLOWS.items():
            for ligne in re.findall(r"^\s*(?:- )?uses:.*$", texte, flags=re.M):
                vues += 1
                self.assertRegex(ligne, r"uses: [\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+\.\d+\.\d+$", nom)
        self.assertGreater(vues, 0)

    def test_meme_action_meme_commit(self):
        commits = {}
        for texte in WORKFLOWS.values():
            for action, commit in re.findall(r"uses: (\S+)@(\S+)", texte):
                commits.setdefault(action, set()).add(commit)
        self.assertEqual([a for a, c in commits.items() if len(c) > 1], [])

    def test_version_de_poetry_figee(self):
        for nom, texte in WORKFLOWS.items():
            self.assertEqual(texte.count("snok/install-poetry@"), len(re.findall(r'^ +version: "\d+\.\d+\.\d+"', texte, flags=re.M)), nom)

    def test_droits_declares_et_lecture_seule_par_defaut(self):
        for nom, texte in WORKFLOWS.items():
            self.assertRegex(texte, r"(?m)^permissions:\n  contents: read$", nom)
            # Seul le job qui enregistre les compteurs garde le jeton GitHub dans sa copie du dépôt.
            sans_jeton = texte.count("persist-credentials: false")
            self.assertEqual(texte.count("uses: actions/checkout@") - sans_jeton, texte.count("contents: write"), nom)

    def test_alertes_attribuees_a_quelqu_un(self):
        for nom in ("run_bot_on_tournament.yaml", "score.yaml"):
            self.assertIn("--assignee cajyl", WORKFLOWS[nom])
            self.assertIn("--add-assignee cajyl || true", WORKFLOWS[nom])

    def test_les_tests_ne_recoivent_aucune_cle(self):
        self.assertNotIn("secrets.", WORKFLOWS["tests.yaml"])


if __name__ == "__main__":
    unittest.main()
