# agwrap

Un wrapper terminal **noir mat, sobre, arrondi et 100 % clavier** en Python + Textual conçu exclusivement pour **Claude Code (`claude`)** et **Antigravity CLI (`agy`)**.

## Points forts

- **Claude Code & Antigravity CLI natifs** : transport NDJSON bidirectionnel (`stream-json`) complet avec permissions, questions interactives (`AskUserQuestion`), sidecars `agy`, interception `/clear`, `/model`, `/mode`, `/resume`, reprise `-c` / `-r`, `--effort`, `--sandbox` et `--debug-ndjson`.
- **Rendu Markdown & coloration syntaxique** : réponses formatées avec titres, listes et blocs de code colorés dans un thème obsidian sans bleu (`#09090b`).
- **Prompt productif** : saisie multiligne (`Shift+Enter` / `Ctrl+J`), autocomplétion fuzzy `@fichier` (`Tab`), file d'attente de prompts pendant qu'un agent travaille, et historique persistant sur disque (`↑` / `↓`).
- **Multi-agentique parallèle (`Ctrl+S`)** : lance plusieurs sessions en parallèle (`Ctrl+N`), suis chaque statut en direct dans la modale (`Ctrl+S`, touches `1-9`, `j/k`, `n`, `x`) ou bascule instantanément via `Alt+1..9`.
- **Statut clair + atmosphère ASCII discrète** : phases écrites directement dans le chat (`◈ Réflexion en cours…`, `⚙ Écriture`, `≈ Réponse en cours…`, chrono live en bas du fil) + animation ASCII en arrière-plan à transitions fluides.
- **Inspecteur d'outils & tiroir Diff Git** : sortie complète des outils (`Ctrl+O`), cheminement de pensée repliable (`Ctrl+T`), et tiroir Git Diff contextuel à droite (`Ctrl+D`, plein écran `f`, hunks `n`/`p`, `s` stage, `x` revert).

## Installation & Lancement

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# Sélecteur clavier (Claude Code ou agy)
.venv/bin/agwrap

# Lancement direct
.venv/bin/agwrap --adapter claude --permission-mode acceptEdits
.venv/bin/agwrap --adapter agy --model gemini-4-hydrogen-medium --permission-mode auto

# Reprendre la dernière session ou une session précise
.venv/bin/agwrap --adapter claude -c
.venv/bin/agwrap --adapter agy -r <conversation_id> --sandbox

# Logger le trafic NDJSON brut pour déboguer
.venv/bin/agwrap --adapter agy --debug-ndjson /tmp/agwrap-ndjson.log
```

## Raccourcis clavier

- `Enter` : envoyer le prompt · `Shift+Enter` / `Ctrl+J` : nouvelle ligne
- `Tab` : compléter `/commande`, `:commande` ou `@fichier`
- `Shift+Tab` / `:mode [mode]` : changer de mode de permissions à chaud
- `Ctrl+O` / `:tools` : inspecter les sorties complètes des outils
- `Ctrl+T` / `:thought` : déplier / replier le cheminement de pensée
- `Ctrl+S` / `:sessions` : ouvrir la modale des sessions (`j/k`, `Enter`, `1-9`, `n`, `x`) · `Alt+1..9` : switch direct
- `Ctrl+N` / `:new` : nouvelle session parallèle · `Ctrl+X` / `Esc` : interrompre le tour en cours
- `Ctrl+D` / `:diff [open|full|off]` : ouvrir / replier le tiroir Diff à droite (`F2` pour focus, `f` plein écran, `n`/`p` hunk, `s` stage, `x` revert)
- `Ctrl+P` : Command Palette · `Ctrl+Q` : quitter proprement
