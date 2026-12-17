# Quick start

macOS, Python 3, and **Antigravity IDE** (or [Cursor](https://cursor.com)). The GitHub CLI (`gh`) is optional until you want private repos and clone-from-dashboard.

## 1. Put it here

```bash
mkdir -p ~/Coding/TOOLS
git clone git@github.com:kylemath/cursor-launcher.git ~/Coding/TOOLS/cursor-launcher
cd ~/Coding/TOOLS/cursor-launcher
```

The scanner expects this tree (create empty category folders if they do not exist yet):

```
~/Coding/RESEARCH/
~/Coding/TEACHING/
~/Coding/TOOLS/          ← this repo lives here
~/Coding/PUZZLES/
~/Coding/HARDWARE/
```

First-level folders under those names become cards. Other first-level folders in `~/Coding` show as **OTHER**. Top-level folders in `~` show as **HOME**. A folder that is not a git repo but holds repos (such as `~/Teaching`) is skipped; each repo inside it is its own card.

## 2. Start the dashboard

```bash
python3 server.py
```

That regenerates `dashboard.html` and opens [http://localhost:8847](http://localhost:8847).

Alternatively, double-click **CursorLauncher.app** (Dock-friendly). To stop: **⏹ Stop server** in the header, or `lsof -ti :8847 | xargs kill`.

Opening `dashboard.html` as a `file://` page is read-only. Clone, run, ports, and pin need the server.

## 3. Connect GitHub (other machine or first time)

```bash
gh auth login
```

Then in the dashboard click **↻ GitHub**. That lists every repo on `kylemath` (public and private) without cloning them.

## What you will see

| Kind | How it appears |
|---|---|
| Folder on **this** machine that already has a GitHub `origin` | Full-color card in RESEARCH / TOOLS / HOME / … — not a second GitHub card |
| Folder on this machine with **no** remote, or not a git repo | Same local card, marked **⊘ local** or a file count |
| Repo on GitHub **not** cloned here | Dashed **☁ GitHub** card — **⬇ Clone** into `~/<name>` |

Nothing in this repo copies other machines' local-only folders or local-only git repos. Pins, recents, and `dashboard.html` are gitignored and stay on each machine. After you clone a GitHub card (or copy a folder yourself), regenerate or restart so it shows as local.

Publishing a local-only folder: **⚙ Manage → 🚀 Publish with defaults**, or the
card **🐙** button (uses recommended defaults after confirm). Same thing from
the terminal (needs `gh auth login`):

```bash
python3 publish_repo.py ~/path/to/project
python3 publish_repo.py ~/path/to/project --preview
```

Static sites default to public + GitHub Pages; backends default to private.
The old terminal `gir` script still works independently.

## Optional

**Shell alias** (add to `~/.zshrc`):

```bash
alias projects='cd ~/Coding/TOOLS/cursor-launcher && python3 server.py'
```

**Cursor CLI** must be at `/usr/local/bin/cursor` for Dock-app launches. If `cursor` works in a terminal but not from the app, install the command from Cursor's palette and confirm that path.

**In-editor Run button** (status-bar **▶ Run :PORT**, `Cmd+Alt+R`, plus **Projects** dashboard button):

```bash
cd ~/Coding/TOOLS/cursor-launcher/extension
npx @vscode/vsce package
"/Applications/Antigravity IDE.app/Contents/Resources/app/bin/antigravity-ide" \
  --install-extension cursor-server-launcher-0.3.0.vsix
# Or for Cursor:
cursor --install-extension cursor-server-launcher-0.3.0.vsix
```

## Troubleshooting

| Problem | Check |
|---|---|
| Empty or missing categories | Folders exist under `~/Coding/RESEARCH` (etc.). Every first-level subfolder is a project; `catalogue.json` is not required. |
| No GitHub cards / no private repos | `gh auth status`, then **↻ GitHub**. |
| Publish says `gh` is not installed | The Dock app has a tiny PATH. `gh` is usually `/opt/homebrew/bin/gh`. Restart **CursorLauncher.app** after `brew install gh` and `gh auth login`. |
| Click does not open Cursor | `cursor --version` in a terminal; install the shell command from Cursor. |
| Clone / Run / Ports do nothing | Use `http://localhost:8847`, not a `file://` dashboard. |
| Port already in use | `lsof -ti :8847 \| xargs kill`, then start again. |

Full feature list: [README.md](README.md).
