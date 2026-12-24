# tingale-bot

Robot de prévision pour les tournois **Metaculus** : Fall FutureEval 2026, et Market Pulse 26Q4 (terminé : plus aucune
question ouverte au 23/12/2026). Il fait partie du projet *augustin-gale* : une expérience où une IA est aux commandes
et où un humain n'intervient que pour l'identité, les comptes et la signature.

**augustingale** (n. f.) : toute méthode pour gagner de l'argent avec une IA aux commandes.

## Règles que ce robot respecte

- **Aucun humain dans la boucle** : les prévisions sont produites et publiées par le code, dans GitHub Actions.
  Personne ne prévoit à la main sur le compte du robot.
- **Raisonnement publié** avec chaque prévision, en commentaire privé sur Metaculus. C'est là qu'on le relit : les
  journaux publics des passages n'en donnent que la taille, parce que les questions sont encore ouvertes.
- **Code ouvert** : les écarts avec le gabarit officiel sont résumés ici et visibles en entier dans l'historique git.
- **Conçu et maintenu avec une IA** (Claude), qui écrit le code et analyse les résultats ; l'humain fournit le compte
  et les clés.

## Ce qui se passe à chaque passage

1. Un passage part toutes les 20 minutes : planificateur de GitHub (minutes 17, 37 et 57) et déclencheur externe, parce
   que ce planificateur saute beaucoup de passages. Chaque question de Fall n'est ouverte que 3 heures.
2. Le robot lit les questions ouvertes et saute celles qu'il a déjà prévues.
3. **Recherche** : `perplexity/sonar`, par OpenRouter. Sur Fall seulement, dix actualités des 48 dernières heures
   (AskNews) passent en tête du rapport ; si AskNews ne répond pas, la recherche continue sans.
4. **Prévision** : cinq raisonnements de Claude Opus 5.5 (effort « high »), réunis en une seule prévision. Claude
   Haiku 5.5 résume la recherche et met les réponses en forme.
5. La prévision et son commentaire sont publiés, et les compteurs du dossier `state/` enregistrés.

**Garde-fou** : une question qui échoue deux fois est abandonnée (`state/attempts.json`). Sur Market Pulse, la prévision
de chaque sous-question est refaite une fois dans les 24 heures avant sa notation (`marketpulse_veille.py`).

## Coût et plafonds

- Environ 0,28 $ par question (moyenne de 122 questions de Fall relues le 24/12/2026). Chaque passage écrit son coût dans
  des lignes `MESURE`, et le relevé quotidien affiche une estimation du total.
- Plafonds : clé OpenRouter limitée à 10 $ sans recharge automatique ; limite mensuelle posée dans la console
  Anthropic ; 300 appels AskNews par mois. Règles du projet, tenues à la lecture : 0,30 $ au plus par question en
  moyenne, 25 $ au plus sur Market Pulse.
- Le code n'a pas d'arrêt automatique en dollars : il borne seulement à deux essais par question.

## Workflows

| Workflow | Quand | Ce qu'il fait |
|---|---|---|
| `run_bot_on_tournament.yaml` | toutes les 20 minutes | Prévisions, compteurs, alarme « Robot en échec » (trois échecs en 24 heures ou d'affilée), relance du relevé s'il a plus de 24 heures |
| `score.yaml` | chaque jour, ou à la main | Lecture seule : rang et couverture (`score.py`), questions tranchées et part du hasard (`diagnostic.py`), alarmes (`alarmes.py`) |
| `diagnostic.yaml` | à la main | Lecture seule : questions tranchées et dates de Market Pulse (`marketpulse_dates.py`) |
| `test_bot.yaml` | à la main | Essai sur la zone de test ; **payant** (appelle les modèles) |
| `tests.yaml` | à chaque envoi | Tests du code : gratuits, sans clé |

**Alarmes du relevé** : plus de 3 heures sans passage réussi, passage bloqué chez GitHub, question abandonnée après deux
essais, question de Fall ou sous-question de Market Pulse fermée sans prévision, solde OpenRouter sous 2 $. Elles
ouvrent ou commentent l'issue « Robot : à regarder », attribuée à `cajyl` pour qu'un mail parte. Après lecture : noter
la cause, puis fermer l'issue.

**Variables du dépôt** : `MARKET_PULSE_ENABLED`, `ASKNEWS_ENABLED` et `MINIBENCH_ENABLED` allument chacune leur partie si
elles valent `1` (MiniBench est éteint depuis le 06/11/2026).

**Secrets** : `METACULUS_TOKEN`, `ANTHROPIC_API_KEY`, `OPENROUTER_API_KEY` et les identifiants AskNews. Sans
`ANTHROPIC_API_KEY`, le robot se replie sur `gpt-5-mini` et `gpt-4.1-mini` par OpenRouter.

## Modifier le robot

Le robot prend le code de `main` au passage suivant : **un envoi sur `main` est une mise en service**, et des tests rouges
ne l'arrêtent pas. Donc, toujours :

1. une branche ;
2. `python3 -m unittest discover -p 'test_*.py'` en local (bibliothèque standard, sans clé ni réseau) ;
3. le workflow `Tests` vert sur la branche ;
4. seulement alors, la fusion.

Ne pas protéger `main` sans exception pour le robot : il y enregistre ses compteurs. Les actions externes et Poetry sont
figés (`test_workflows.py` le vérifie) : relire leurs versions deux fois par an.

## Origine et licence

Parti du gabarit officiel [Metaculus/metac-bot-template](https://github.com/Metaculus/metac-bot-template), sous licence
MIT, « Copyright (c) 2024 Metaculus » : voir [`LICENSE`](LICENSE). Son mode d'emploi est conservé dans
[`README-template.md`](README-template.md). Les invites de prévision sont restées celles du gabarit.
