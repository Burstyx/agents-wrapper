# agwrap

Un wrapper CLI/TUI moderne en **Python + Textual** qui pilote un agent de code en arrière-plan (mode **stream-json structuré** pour Claude Code & Antigravity CLI, ou **PTY** pour Aider/Codex/agents génériques) dans une interface split-pane centrée sur les diffs Git et les commandes rapides.

## Installation & Lancement rapide

```bash
cd /home/antigravity/agwrap
uv venv .venv
uv pip install --python .venv/bin/python -e ".[dev]"

# Lancer en mode démo (agent mock intégré, 0 token API consommé)
.venv/bin/agwrap

# Lancer avec Claude Code (transport structuré claude-stream + modal d'approbation)
.venv/bin/agwrap --adapter claude --cwd /chemin/du/projet
.venv/bin/agwrap --adapter claude --model sonnet --permission-mode acceptEdits

# Lancer avec Antigravity CLI (transport structuré agy-stream + sidecars /usage /models)
.venv/bin/agwrap --adapter agy --cwd /chemin/du/projet
.venv/bin/agwrap --adapter agy --model gemini-4-hydrogen-medium --permission-mode auto

# Lancer avec une commande custom (adaptateur et transport déduits automatiquement)
.venv/bin/agwrap --cmd "aider --no-auto-commits"
.venv/bin/agwrap --list-adapters
```

## Architecture

```text
src/agwrap/
├── cli.py          # Entrée CLI (--cmd, --adapter, --transport, --model, --permission-mode, --cwd)
├── adapters.py     # Profils d'agents (mock, claude, agy, aider, codex, generic) & commandes
├── events.py       # Modèle d'événements normalisés (SessionInit, TextDelta, ToolCall, PermissionRequest...)
├── transports.py   # PTYTransport, ClaudeStreamTransport (NDJSON), AgyStreamTransport (NDJSON + sidecars)
├── process.py      # Wrapper PTY asynchrone + nettoyage ANSI (SGR conservé)
├── git_diff.py     # Détection Git live, parsing DiffHunk, stage/unstage/revert, rendu Rich
├── mock_agent.py   # Agent interactif intégré exécuté dans le PTY pour tester sans tokens
└── ui/
    ├── app.py      # Application Textual split-pane + Palette Ctrl+P + routage / vs :
    ├── widgets.py  # StatusBanner, FileChangeItem, DiffExplorerPane, PermissionModal, ConfirmRevertModal, CommandInput
    └── styles.tcss # Thème sombre Tokyo Night
```

## Utilisation & Raccourcis

- **Prompt / commandes agent (`/`)** : envoyées à l'agent (avec gestion automatique des commandes locales `agy` comme `/usage`, `/models`, `/agents`, `/credits` via sidecar sans casser le flux JSON), complétion `Tab` et barre de suggestions.
- **Approvals Claude Code** : les requêtes `can_use_tool` affichent une modale interactive (`y` = Allow once, `a` = Allow session, `n`/`Esc` = Deny).
- **Commandes wrapper (`:`)** : `:help`, `:refresh`, `:stage`, `:unstage`, `:revert`, `:start`, `:stop`, `:restart`, `:interrupt`, `:diff`, `:clear`, `:quit`.
- **Raccourcis clavier** :
  - `Ctrl+P` : Command Palette unifiée (actions wrapper + slash commands de l'agent)
  - `Ctrl+D` : afficher / masquer le panneau Diff Explorer
  - `Ctrl+R` : rafraîchir les diffs Git
  - `Ctrl+X` : envoyer `SIGINT` à l'agent
  - `Ctrl+L` : vider le flux agent
  - `F2` : basculer le focus (`Input` → `Liste de fichiers` → `Diff`)
  - `s` / `x` / `r` (dans Diff Explorer) : stage/unstage, revert (modal), refresh
  - `Ctrl+Q` : quitter proprement
