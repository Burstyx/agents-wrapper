# agwrap

Un wrapper terminal **noir mat, sobre, arrondi et 100 % clavier** en Python + Textual conçu exclusivement pour **Claude Code (`claude`)** et **Antigravity CLI (`agy`)**.

## Installation globale (commande `agwrap`)

### Option 1 — Depuis GitHub directement (sans cloner)
```bash
uv tool install git+https://github.com/Burstyx/agents-wrapper.git
```

### Option 2 — Depuis le repo cloné (recommandée, suit tes `git pull`)
```bash
./install.sh
# ou directement :
uv tool install -e .
```

### Option 3 — Via `pipx`
```bash
pipx install -e .
```

> Si ton terminal ne trouve pas encore `agwrap` juste après l'installation, exécute `uv tool update-shell` (ou ajoute `~/.local/bin` à ton `PATH`) puis rouvre ton terminal.

## Lancement

```bash
# Sélecteur clavier (Claude Code ou Antigravity CLI)
agwrap

# Lancement direct
agwrap --adapter claude
agwrap --adapter agy --permission-mode auto

# Reprendre la dernière session ou une session précise
agwrap --adapter claude -c
agwrap --adapter agy -r <conversation_id> --sandbox

# Logger le trafic NDJSON brut pour déboguer
agwrap --adapter agy --debug-ndjson /tmp/agwrap-ndjson.log
```

## Points forts

- **Claude Code & Antigravity CLI natifs** : transport NDJSON bidirectionnel (`stream-json`) complet avec permissions, questions interactives (`AskUserQuestion`), sidecars `agy`, interception `/clear`, `/model`, `/mode`, `/resume`, reprise `-c` / `-r`, `--effort`, `--sandbox` et `--debug-ndjson`.
- **Rendu Markdown & coloration syntaxique** : réponses formatées avec titres, listes et blocs de code colorés, en héritant directement du fond natif de ton terminal (compatible terminaux transparents).
- **Prompt productif** : saisie multiligne (`Shift+Enter` / `Ctrl+J`), autocomplétion fuzzy `@fichier` (`Tab`), file d'attente de prompts pendant qu'un agent travaille, et historique persistant sur disque (`↑` / `↓`).
- **Multi-agentique parallèle (`Ctrl+S`)** : lance plusieurs sessions en parallèle (`Ctrl+N`), suis chaque statut en direct dans la modale (`Ctrl+S`, touches `1-9`, `j/k`, `n`, `x`) ou bascule instantanément via `Alt+1..9`.
- **Statut clair + atmosphère ASCII discrète** : phases écrites directement dans le chat (`◈ Réflexion en cours…`, `⚙ Écriture`, `≈ Réponse en cours…`, chrono live en bas du fil) + animation ASCII en arrière-plan à transitions fluides.
- **Inspecteur d'outils & tiroir Diff Git** : sortie complète des outils (`Ctrl+O`), cheminement de pensée repliable (`Ctrl+T`), et tiroir Git Diff contextuel à droite (`Ctrl+D`, plein écran `f`, hunks `n`/`p`, `s` stage, `x` revert).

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

## Développement & Tests

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"
.venv/bin/pytest -v tests/test_poc.py
```
