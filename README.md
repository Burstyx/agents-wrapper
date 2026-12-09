# agwrap

Un wrapper terminal **minimaliste, multi-agentique et productif** en Python + Textual pour enrichir **Claude Code (`claude`)**, **Antigravity CLI (`agy`)**, Aider, Codex et d'autres agents CLI.

## Points forts

- **Lancement zéro-config** : `agwrap` sans argument détecte les agents installés sur ta machine et ouvre le sélecteur interactif (`claude`, `agy`, `mock` démo, `aider`, `codex`, `generic`).
- **Multi-agentique en parallèle** : lance plusieurs sessions en simultané (`Ctrl+N` / `:new`), suis l'état animé en temps réel de chaque agent dans la **sidebar** (`Ctrl+B`), et bascule instantanément (`Alt+1..9` ou clic).
- **Atmosphère ASCII générative & réactive** : animation dédiée selon ce que fait l'agent actif (`Réflexion`, `Réponse en cours`, `Écriture/Outil`, `Approbation requise`), avec **dissolution animée** dès que le tour est terminé.
- **Cheminement de pensée visible** : stream des `thinking` deltas en direct puis repliage automatique (`Ctrl+T` ou clic pour déplier/replier).
- **Diff Workspace orienté productivité** : cycle `Ctrl+D` (**Split → Diff Plein Écran → Focus Agent**), double numérotation de lignes avant/après, saut par hunk (`n`/`p`), `s` (stage/unstage), `x` (revert avec confirmation).

## Installation & Lancement

```bash
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# Sélecteur interactif sans paramètre
.venv/bin/agwrap

# Mode démo immédiat (agent mock structuré, 0 token API)
.venv/bin/agwrap --demo

# Lancement direct Claude Code ou Antigravity CLI
.venv/bin/agwrap --adapter claude --model sonnet --permission-mode acceptEdits
.venv/bin/agwrap --adapter agy --model gemini-4-hydrogen-medium --permission-mode auto
```

## Raccourcis principaux

- `Ctrl+N` / `:new` : lancer une nouvelle session parallèle
- `Ctrl+B` / `:sidebar` : afficher / masquer la sidebar des sessions
- `Alt+1..9` : basculer directement vers une session
- `Ctrl+T` / `:thought` : déplier / replier le cheminement de pensée
- `Ctrl+D` / `:diff [full|split|off]` : basculer **Split → Diff Plein Écran → Focus Agent**
- `n` / `p` (dans le Diff Explorer) : sauter au hunk suivant / précédent
- `s` / `x` / `r` (dans le Diff Explorer) : stage/unstage, revert (modale), refresh
- `Ctrl+P` : Command Palette unifiée (sessions, actions wrapper, slash commands agent)
- `Ctrl+X` : envoyer `SIGINT` à l'agent actif · `Ctrl+Q` : arrêter proprement toutes les sessions et quitter
