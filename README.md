# agwrap

Un wrapper terminal **noir mat, sobre, arrondi et 100 % clavier** en Python + Textual pour enrichir **Claude Code (`claude`)**, **Antigravity CLI (`agy`)**, Aider, Codex et d'autres agents CLI.

## Points forts

- **Design Obsidian minimaliste** : fond noir mat (`#09090b`), cartes arrondies, zéro bouton souris, navigation complète au clavier (`j/k`, `Tab`, `Enter`, `Esc`).
- **Lancement zéro-config** : `agwrap` sans argument détecte les agents installés sur ta machine et ouvre le sélecteur clavier (`p` pour changer le mode de permissions, `m` pour saisir un modèle, `Entrée` pour lancer).
- **Multi-agentique via Modale (`Ctrl+S`)** : lance plusieurs sessions parallèles (`Ctrl+N` / `:new`), suis l'état animé de chaque session dans la modale (`Ctrl+S` / `:sessions`, touches `1-9`, `j/k`, `n`, `x`) ou via `Alt+1..9`.
- **Atmosphère ASCII monochrome & dissolution** : animation générative dédiée selon l'activité (`thinking`, `responding`, `writing`, `approval`), qui se dissout proprement dès la fin du tour.
- **Cheminement de pensée visible** : stream en direct puis repliage automatique sur une ligne (`Ctrl+T` / `:thought` pour déplier/replier).
- **Tiroir Diff contextuel à droite** : masqué tant que le repo est propre, apparaît automatiquement dès qu'un fichier change, repliable/dépliable via `Ctrl+D`, et plein écran avec `f` (numéros de lignes avant/après, saut par hunk `n`/`p`, `s` stage, `x` revert).

## Installation & Lancement

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# Sélecteur clavier sans paramètre
.venv/bin/agwrap

# Mode démo immédiat (agent mock structuré, 0 token API)
.venv/bin/agwrap --demo

# Lancement direct Claude Code ou Antigravity CLI
.venv/bin/agwrap --adapter claude --model sonnet --permission-mode acceptEdits
.venv/bin/agwrap --adapter agy --model gemini-4-hydrogen-medium --permission-mode auto
```

## Raccourcis clavier

- `Ctrl+S` / `:sessions` : ouvrir la modale des sessions parallèles (`j/k`, `Enter`, `1-9`, `n` new, `x` close)
- `Ctrl+N` / `:new` : lancer une nouvelle session parallèle
- `Alt+1..9` : basculer directement vers une session
- `Ctrl+T` / `:thought` : déplier / replier le cheminement de pensée
- `Ctrl+D` / `:diff [open|full|off]` : ouvrir / replier le tiroir Diff à droite
- Dans le Diff (`F2` pour focus) : `j/k` naviguer, `h/l`/`Tab` changer de panneau, `f` plein écran, `n`/`p` hunk, `s` stage/unstage, `x` revert, `Esc` retour
- `Ctrl+P` : Command Palette · `Ctrl+X` : `SIGINT` · `Ctrl+Q` : quitter proprement
