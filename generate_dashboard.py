#!/usr/bin/env python3
"""
Generate a local Cursor project launcher dashboard.
Scans the entire CODING folder and creates an HTML page
with clickable cards that open projects in Cursor.
"""

import fnmatch
import json
import os
import re
import sqlite3
import subprocess
import html
import urllib.request
import urllib.error
import urllib.parse
from pathlib import Path
from datetime import datetime
from typing import List, Dict, Optional, Set
import base64

import server_launcher
import github_repos

# Cache for remote public/private lookups (keyed by "owner/repo")
VISIBILITY_CACHE_FILE = Path(__file__).parent / ".visibility_cache.json"
_VIS_CACHE: Optional[Dict[str, str]] = None

# Configuration
CODING_ROOT = Path.home() / "Coding"
OUTPUT_FILE = Path(__file__).parent / "dashboard.html"
PUBLIC_OUTPUT_FILE = Path(__file__).parent / "dashboard_public.html"

# Public mode (--public): produce a shareable dashboard that contains only
# repos that are public on GitHub, no home-folder scan, and no absolute
# local paths. The default (private) mode is unchanged and stays local-only.
PUBLIC_MODE = False
PINNED_FILE = Path(__file__).parent / "pinned.json"
CURSOR_STORAGE = Path.home() / "Library/Application Support/Cursor/User/globalStorage/storage.json"
CURSOR_STATE_DB = Path.home() / "Library/Application Support/Cursor/User/globalStorage/state.vscdb"
ANTIGRAVITY_STORAGE = Path.home() / "Library/Application Support/Antigravity IDE/User/globalStorage/storage.json"
ANTIGRAVITY_STATE_DB = Path.home() / "Library/Application Support/Antigravity IDE/User/globalStorage/state.vscdb"
CATALOGUE_FILE = "catalogue.json"
SCREENSHOT_FILE = "screenshot.png"
GROUPS_FILE = Path(__file__).parent / "repo_groups.json"
GROUPS_LOCAL_FILE = Path(__file__).parent / "repo_groups.local.json"
REPOS_FILE = Path(__file__).parent / "repos.json"
REPOS_LOCAL_FILE = Path(__file__).parent / "repos.local.json"
IGNORE_FOLDERS_FILE = Path(__file__).parent / ".ignoreFolders"

# Main categories (subdirectories to scan recursively)
MAIN_CATEGORIES = ["RESEARCH", "TEACHING", "TOOLS", "PUZZLES", "HARDWARE"]

# Agent workspace roots scanned locally (never in --public mode) so worktrees
# and scratch projects created by Claude, Cursor, Antigravity, and Codex appear
# alongside regular projects.
CLAUDE_DIR = Path.home() / ".claude"
CLAUDE_WORKTREES_DIR = CLAUDE_DIR / "worktrees"
CLAUDE_SCRATCH_DIR = Path.home() / "Library/Application Support/Claude/scratch-workspaces"
CURSOR_WORKTREES_DIR = Path.home() / ".cursor/worktrees"
ANTIGRAVITY_AGENT_DIRS = [
    ("antigravity-worktree", Path.home() / ".gemini/antigravity/worktrees", 2),
    ("antigravity-scratch", Path.home() / ".gemini/antigravity/scratch", 2),
    ("antigravity-playground", Path.home() / ".gemini/antigravity/playground", 2),
]
CODEX_DIR = Path.home() / ".codex"
CODEX_AGENT_DIRS = [
    ("codex-worktree", CODEX_DIR / "worktrees", 2),
    ("codex-project", CODEX_DIR / "projects", 2),
]
CLAUDE_INTERNAL_DIRS = {
    'backups', 'bridge-spawn', 'cache', 'debug', 'downloads', 'file-history',
    'ide', 'plans', 'plugins', 'projects', 'session-env', 'sessions',
    'shell-snapshots', 'skills', 'spares', 'state', 'statsig', 'telemetry',
    'todos', 'uploads', 'worktrees',
}
CODEX_INTERNAL_DIRS = {
    'cache', 'history', 'log', 'logs', 'plugins', 'projects', 'rules',
    'sessions', 'skills', 'tmp', 'worktrees',
}

PROJECT_MARKERS = {
    '.git', 'catalogue.json', 'package.json', 'pyproject.toml', 'requirements.txt',
    'Cargo.toml', 'go.mod', 'Makefile', 'CMakeLists.txt', 'index.html',
    'README.md', 'readme.md', 'app.py', 'main.py', 'manage.py',
}
PROJECT_CODE_EXTS = {
    '.py', '.js', '.ts', '.tsx', '.jsx', '.html', '.htm', '.css', '.md',
    '.sh', '.rs', '.go', '.c', '.cpp', '.h', '.hpp', '.tex', '.ipynb',
    '.rb', '.java', '.swift', '.kt', '.r', '.R', '.jl',
}

# Folders to ignore
IGNORE_FOLDERS = {'.git', 'node_modules', 'venv', '__pycache__', '.vscode', '.cursor',
                  '.antigravity-ide', '.agents',
                  'build', 'dist', '.DS_Store', 'env', '.env'}

# How many recent projects to show
MAX_RECENT = 10
# Agent worktrees untouched longer than this (with no uncommitted edits) are
# flagged as stale and hidden from the main dashboard until toggled on.
AGENT_STALE_DAYS = 30

# Standard macOS / cloud home folders that are never projects.
# These are excluded entirely from scanning and from every view.
COMMON_OSX_FOLDERS = {
    'Applications', 'Desktop', 'Documents', 'Downloads', 'Library',
    'Movies', 'Music', 'Pictures', 'Public', 'Dropbox',
    'OneDrive', 'Google Drive', 'GoogleDrive', 'Creative Cloud Files',
    'Sites', 'iCloud Drive', 'Parallels', 'VirtualBox VMs',
}


def load_ignore_patterns() -> List[str]:
    """Load folder ignore patterns from .ignoreFolders (repo root and ~), .gitignore-style."""
    patterns: List[str] = []
    for path in (IGNORE_FOLDERS_FILE, Path.home() / ".ignoreFolders"):
        if not path.is_file():
            continue
        try:
            for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
                line = raw.strip()
                if not line or line.startswith("#"):
                    continue
                line = line.rstrip("/")
                if line:
                    patterns.append(line)
        except OSError:
            pass
    return patterns


def is_ignored_folder(name: str, patterns: List[str]) -> bool:
    """Return True if folder name matches any pattern from .ignoreFolders."""
    return any(fnmatch.fnmatch(name, pat) for pat in patterns)


def _read_json_file(path: Path) -> Optional[Dict]:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def load_json_prefer_local(public_path: Path) -> Optional[Dict]:
    """Prefer the gitignored *.local.json copy, then the committed public file."""
    local_path = public_path.with_name(f"{public_path.stem}.local.json")
    return _read_json_file(local_path) or _read_json_file(public_path)


def load_repos_catalog() -> Dict:
    """Full repo list for the sorter. Local file includes private names."""
    return load_json_prefer_local(REPOS_FILE) or {"repos": []}


def public_repo_names(catalog: Optional[Dict] = None) -> Set[str]:
    """Repo names that are safe to publish (visibility == public)."""
    data = catalog if catalog is not None else load_repos_catalog()
    names: Set[str] = set()
    for repo in data.get("repos") or []:
        if not isinstance(repo, dict):
            continue
        vis = str(repo.get("visibility") or "").lower()
        name = repo.get("name")
        if name and vis == "public":
            names.add(name)
    return names


def sanitize_groups_for_public(group_data: Dict, allowed_names: Set[str]) -> Dict:
    """Drop private / unknown repo names from sorter groups."""
    allowed_lower = {n.lower() for n in allowed_names}
    columns = []
    by_repo: Dict[str, Dict] = {}
    for col in group_data.get("columns") or []:
        names = []
        seen = set()
        for name in col.get("names") or []:
            if not name or name.lower() in seen:
                continue
            if name not in allowed_names and name.lower() not in allowed_lower:
                continue
            seen.add(name.lower())
            names.append(name)
        if not names and str(col.get("id")) != "general":
            continue
        title = (col.get("title") or "Untitled").strip() or "Untitled"
        cid = str(col.get("id") or title)
        entry = {"id": cid, "title": title}
        cleaned = {"id": cid, "title": title, "names": names}
        columns.append(cleaned)
        for name in names:
            by_repo[name] = entry
            by_repo[name.lower()] = entry
    return {
        "columns": columns,
        "by_repo": by_repo,
        "colsPerRow": str(group_data.get("colsPerRow") or "auto"),
    }


def write_public_identity_files() -> Dict[str, int]:
    """Write anonymized repos.json + repo_groups.json for the public repo."""
    catalog = load_repos_catalog()
    public_names = public_repo_names(catalog)
    public_repos = []
    for repo in catalog.get("repos") or []:
        if not isinstance(repo, dict):
            continue
        if str(repo.get("visibility") or "").lower() != "public":
            continue
        public_repos.append({
            "name": repo.get("name") or "",
            "description": repo.get("description") or "",
            "visibility": "public",
        })
    repos_out = {
        "count": len(public_repos),
        "generated": datetime.now().strftime("%Y-%m-%d"),
        "owner": catalog.get("owner") or "",
        "public_count": len(public_repos),
        "repos": public_repos,
    }
    REPOS_FILE.write_text(json.dumps(repos_out, indent=2, ensure_ascii=False) + "\n",
                          encoding="utf-8")

    groups = load_json_prefer_local(GROUPS_FILE) or {"columns": []}
    public_groups = sanitize_groups_for_public(groups, public_names)
    groups_out = {
        "saved": datetime.now().isoformat(),
        "colsPerRow": public_groups.get("colsPerRow") or "auto",
        "public": True,
        "columns": public_groups.get("columns") or [],
    }
    GROUPS_FILE.write_text(json.dumps(groups_out, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
    return {
        "public_repos": len(public_repos),
        "public_groups": len(groups_out["columns"]),
    }


def anonymize_project_for_public(project: Dict) -> None:
    """Strip local machine state so the public dashboard stays anonymous."""
    project["is_pinned"] = False
    project["cursor_recent_idx"] = None
    project["path"] = ""
    project["runnable"] = False
    project["server_url"] = None
    project["server_port"] = None
    project["port_designated"] = False
    project["port_conflict"] = False
    g = project.get("git") or {}
    g["uncommitted"] = 0
    g["file_count"] = 0
    g["remote_url"] = None
    for branch in g.get("branches") or []:
        branch["ahead"] = 0
        branch["behind"] = 0
    project["git"] = g


def load_repo_groups() -> Dict:
    """Load sorter groups. Prefers repo_groups.local.json (private names)."""
    data = load_json_prefer_local(GROUPS_FILE)
    if not data:
        return {"columns": [], "by_repo": {}, "colsPerRow": "auto"}
    columns = data.get("columns") or []
    by_repo: Dict[str, Dict] = {}
    for col in columns:
        title = (col.get("title") or "Untitled").strip() or "Untitled"
        cid = str(col.get("id") or title)
        entry = {"id": cid, "title": title}
        for name in col.get("names") or []:
            if not name:
                continue
            by_repo[name] = entry
            by_repo[name.lower()] = entry
    return {
        "columns": columns,
        "by_repo": by_repo,
        "colsPerRow": str(data.get("colsPerRow") or "auto"),
    }


def assign_sorter_group(project: Dict, by_repo: Dict) -> None:
    """Attach sorter_group / sorter_group_id by matching repo or folder name."""
    keys = []
    git = project.get("git") or {}
    for key in (
        git.get("repo_name"),
        project.get("id"),
        Path(project["path"]).name if project.get("path") else None,
        project.get("title"),
        (project.get("rel_path") or "").rsplit("/", 1)[-1],
    ):
        if key and key not in keys:
            keys.append(key)
    hit = None
    matched = None
    for key in keys:
        if key in by_repo:
            hit = by_repo[key]
            matched = key
            break
        low = by_repo.get(key.lower())
        if low:
            hit = low
            matched = key
            break
    project["sorter_group"] = hit["title"] if hit else ""
    project["sorter_group_id"] = hit["id"] if hit else ""
    project["sorter_repo"] = matched or (keys[0] if keys else "")


def _project_name_keys(project: Dict) -> List[str]:
    keys = []
    git = project.get("git") or {}
    for key in (
        git.get("repo_name"),
        project.get("id"),
        Path(project["path"]).name if project.get("path") else None,
        project.get("title"),
        (project.get("rel_path") or "").rsplit("/", 1)[-1],
    ):
        if key and key not in keys:
            keys.append(key)
    return keys


def order_projects_by_names(projects: List[Dict], names: List[str]) -> List[Dict]:
    index = {n.lower(): i for i, n in enumerate(names) if n}
    def sort_key(p):
        for key in _project_name_keys(p):
            if key.lower() in index:
                return (0, index[key.lower()])
        return (1, (p.get("title") or "").lower())
    return sorted(projects, key=sort_key)


def item_filter_attrs(project: Dict) -> str:
    """data-* attributes used by location + sorter-group filters."""
    cat = html.escape(str(project.get("category") or ""), quote=True)
    pinned = "true" if project.get("is_pinned") else "false"
    source = html.escape(str(project.get("source") or "local"), quote=True)
    gid = html.escape(str(project.get("sorter_group_id") or ""), quote=True)
    glabel = html.escape(str(project.get("sorter_group") or ""), quote=True)
    repo = html.escape(str(project.get("sorter_repo") or ""), quote=True)
    stale = "true" if project.get("is_stale") else "false"
    raw_vis = str(((project.get("git") or {}).get("visibility") or "")).lower()
    vis = raw_vis if raw_vis in ("public", "private") else "local"
    extra = ""
    if not PUBLIC_MODE and project.get("path"):
        extra += f' data-path="{html.escape(str(project["path"]), quote=True)}"'
    if project.get("source") == "github" and project.get("id"):
        extra += f' data-repo-name="{html.escape(str(project["id"]), quote=True)}"'
    return (
        f'data-category="{cat}" data-pinned="{pinned}" '
        f'data-source="{source}" data-group="{gid}" data-group-label="{glabel}" '
        f'data-repo="{repo}" data-stale="{stale}" data-visibility="{vis}"{extra}'
    )


def group_select_html(project: Dict, columns: List[Dict]) -> str:
    """Dropdown to reassign a project to a sorter group."""
    if PUBLIC_MODE:
        return html.escape(project.get("sorter_group") or "—")
    current = str(project.get("sorter_group_id") or "general")
    repo = html.escape(str(project.get("sorter_repo") or ""), quote=True)
    opts = []
    for col in columns:
        cid = str(col.get("id") or "")
        if not cid:
            continue
        title = (col.get("title") or "Untitled").strip() or "Untitled"
        sel = " selected" if cid == current else ""
        opts.append(
            f'<option value="{html.escape(cid, quote=True)}"{sel}>{html.escape(title)}</option>'
        )
    if not opts:
        return html.escape(project.get("sorter_group") or "—")
    return (
        f'<select class="group-pick" data-repo="{repo}" '
        f'onclick="event.stopPropagation()" onchange="changeProjectGroup(this, event)">'
        f'{"".join(opts)}</select>'
    )


def _js_str(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


def immediate_git_repos(folder: Path) -> List[Path]:
    """Child directories that are git repos.

    Empty when ``folder`` is itself a repo — nested repos stay inside that
    project. A plain folder that only holds repos (``~/Teaching``) returns
    those children so the wrapper is not a card.
    """
    try:
        if (folder / '.git').exists():
            return []
    except OSError:
        return []
    repos: List[Path] = []
    try:
        for child in sorted(folder.iterdir()):
            if not child.is_dir() or child.name.startswith('.') or child.name in IGNORE_FOLDERS:
                continue
            try:
                if (child / '.git').exists():
                    repos.append(child)
            except OSError:
                continue
    except (PermissionError, OSError):
        return []
    return repos


def folders_to_scan(folder: Path) -> List[Path]:
    """Replace a non-repo that contains repos with those repos."""
    nested = immediate_git_repos(folder)
    return nested if nested else [folder]


def _append_scanned(projects: List[Dict], folder: Path, category: str,
                     pinned_paths: List[str], cursor_recent: List[str],
                     seen_paths: Set[str]) -> None:
    """Add ``folder``, or each repo inside it when the folder is only a wrapper."""
    folder_str = str(folder)
    if folder_str in seen_paths:
        return
    seen_paths.add(folder_str)
    for target in folders_to_scan(folder):
        target_str = str(target)
        if target_str != folder_str:
            if target_str in seen_paths:
                continue
            seen_paths.add(target_str)
        project = create_project_entry(target, category, pinned_paths, cursor_recent)
        if project:
            projects.append(project)


def _looks_like_project(path: Path) -> bool:
    """True if ``path`` looks like a real project or worktree (not empty or dotfile-only)."""
    if not path.is_dir():
        return False
    try:
        entries = [e for e in os.listdir(path) if e != '.DS_Store']
    except OSError:
        return False
    if not entries:
        return False
    non_hidden = [e for e in entries if not e.startswith('.')]
    if not non_hidden:
        return False
    if set(entries) & PROJECT_MARKERS:
        return True
    code_files = [
        e for e in non_hidden
        if (path / e).is_file() and Path(e).suffix in PROJECT_CODE_EXTS
    ]
    return len(code_files) >= 2


def _iter_agent_project_dirs(root: Path, max_depth: int = 2) -> List[Path]:
    """Find project-like directories under an agent workspace root without descending into projects."""
    if not root.is_dir():
        return []
    found: List[Path] = []

    def _walk(curr: Path, depth: int) -> None:
        if depth > max_depth:
            return
        try:
            children = sorted(curr.iterdir())
        except (PermissionError, OSError):
            return
        for child in children:
            if not child.is_dir() or child.name.startswith('.') or child.name in IGNORE_FOLDERS:
                continue
            if _looks_like_project(child):
                found.append(child)
            elif depth < max_depth:
                _walk(child, depth + 1)

    _walk(root, 1)
    return found


def _agent_entry_title(project_dir: Path, parent_hint: Optional[str], base_title: str) -> str:
    """Make worktree/agent folder titles clearly identify both parent project and worktree."""
    leaf = project_dir.name
    if parent_hint:
        if base_title.lower() == leaf.lower():
            return f"{parent_hint} · {leaf}"
        if leaf.lower() not in base_title.lower():
            return f"{base_title} · {leaf}"
    return base_title


def _agent_prefix(project_dir: Path, parent_hint: Optional[str]) -> str:
    """Derive a stable grouping prefix for an agent worktree or scratch project."""
    if parent_hint and not re.match(r'^[0-9a-f-]{8,}$', parent_hint, re.I):
        return parent_hint
    name = project_dir.name
    # Strip common agent/worktree/date/hash suffixes so siblings group together.
    cleaned = re.sub(r'[-_](?:agent|worktree|wt)[-_][A-Za-z0-9_-]+$', '', name, flags=re.I)
    cleaned = re.sub(r'[-_]\d{4}-\d{2}-\d{2}(?:[-_][A-Za-z0-9]+)?$', '', cleaned)
    cleaned = re.sub(r'[-_][0-9a-f]{6,}$', '', cleaned, flags=re.I)
    return cleaned or name


def _format_age_days(age_days: float) -> str:
    d = max(0, int(age_days))
    if d < 1:
        return "today"
    if d < 60:
        return f"{d}d"
    if d < 365:
        return f"{d // 30}mo"
    return f"{d // 365}y"


def _is_stale_agent(entry: Dict, now_ts: float) -> bool:
    """True when an agent folder has no uncommitted work and is older than AGENT_STALE_DAYS."""
    git = entry.get('git') or {}
    if git.get('is_repo') and git.get('uncommitted', 0) > 0:
        return False
    latest = max(entry.get('last_commit_ts') or 0, entry.get('mtime') or 0)
    if latest <= 0:
        return True
    return (now_ts - latest) > (AGENT_STALE_DAYS * 86400)


def _group_agent_projects(entries: List[Dict], now_ts: Optional[float] = None) -> List[Dict]:
    """Collapse agent worktrees sharing a project prefix into one grouped entry."""
    if not entries:
        return []
    now = now_ts if now_ts is not None else datetime.now().timestamp()
    buckets: Dict[str, List[Dict]] = {}
    order: List[str] = []
    for entry in entries:
        prefix = entry.get('agent_prefix') or entry.get('id') or entry.get('title') or ''
        key = prefix.lower()
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(entry)

    grouped: List[Dict] = []
    for key in order:
        items = buckets[key]
        items.sort(
            key=lambda p: (
                not _is_stale_agent(p, now),
                max(p.get('last_commit_ts') or 0, p.get('mtime') or 0),
            ),
            reverse=True,
        )
        rep = dict(items[0])
        prefix = rep.get('agent_prefix') or rep.get('title')
        latest_ts = max(
            max(p.get('last_commit_ts') or 0, p.get('mtime') or 0)
            for p in items
        )
        age_days = max(0.0, (now - latest_ts) / 86400.0) if latest_ts > 0 else 999.0
        group_items = []
        tags: List[str] = []
        for p in items:
            p_ts = max(p.get('last_commit_ts') or 0, p.get('mtime') or 0)
            p_age = max(0.0, (now - p_ts) / 86400.0) if p_ts > 0 else 999.0
            g = p.get('git') or {}
            group_items.append({
                'name': Path(p['path']).name,
                'path': p['path'],
                'rel_path': p.get('rel_path', ''),
                'age_label': _format_age_days(p_age),
                'is_stale': _is_stale_agent(p, now),
                'orphaned': bool(g.get('orphaned_worktree')),
                'dirty': int(g.get('uncommitted') or 0),
                'runnable': bool(p.get('runnable')),
                'agent_source': p.get('agent_source') or 'agent',
            })
            for t in (p.get('tags') or []):
                if t not in tags:
                    tags.append(t)

        rep['agent_prefix'] = prefix
        rep['agent_count'] = len(items)
        rep['agent_group_items'] = group_items
        rep['age_days'] = round(age_days, 1)
        rep['age_label'] = _format_age_days(age_days)
        rep['is_stale'] = all(item['is_stale'] for item in group_items)
        rep['tags'] = tags
        if len(items) > 1:
            rep['title'] = prefix
            sources = sorted({i['agent_source'] for i in group_items})
            rep['oneLiner'] = (
                f"{len(items)} agent worktrees ({', '.join(sources)}) · "
                f"newest {rep['age_label']} ago"
            )
            rep['description'] = rep['oneLiner']
        grouped.append(rep)

    return grouped


def scan_agent_projects(local_projects: List[Dict], pinned_paths: List[str],
                        cursor_recent: List[str], seen_paths: Set[str]) -> List[Dict]:
    """Discover project-like folders inside Claude, Cursor, Antigravity, and Codex agent dirs."""
    discovered: List[Dict] = []

    def _add(target: Path, agent_tag: str, parent_hint: Optional[str] = None) -> None:
        target_str = str(target)
        if target_str in seen_paths:
            return
        seen_paths.add(target_str)
        entry = create_project_entry(target, "AGENTS", pinned_paths, cursor_recent)
        if not entry:
            return
        prefix = _agent_prefix(target, parent_hint)
        entry['agent_prefix'] = prefix
        entry['title'] = _agent_entry_title(target, parent_hint, entry['title'])
        entry['agent_source'] = agent_tag
        tags = list(entry.get('tags') or [])
        if agent_tag not in tags:
            tags.insert(0, agent_tag)
        entry['tags'] = tags
        discovered.append(entry)

    # 1. Per-project worktrees (.claude/worktrees/* and .cursor/worktrees/*)
    for proj in local_projects:
        proj_path = Path(proj['path'])
        for subdir, tag in (('.claude', 'claude-code'), ('.cursor', 'cursor-agent')):
            wt_dir = proj_path / subdir / 'worktrees'
            if not wt_dir.is_dir():
                continue
            for wt in _iter_agent_project_dirs(wt_dir, max_depth=2):
                _add(wt, tag, parent_hint=proj_path.name)

    # 2. Cursor global worktrees (~/.cursor/worktrees/<repo>/<id>)
    if CURSOR_WORKTREES_DIR.is_dir():
        for wt in _iter_agent_project_dirs(CURSOR_WORKTREES_DIR, max_depth=2):
            rel_parts = wt.relative_to(CURSOR_WORKTREES_DIR).parts
            parent_hint = rel_parts[0] if len(rel_parts) >= 2 else None
            _add(wt, 'cursor-agent', parent_hint=parent_hint)

    # 3. Claude global worktrees, scratch workspaces, and any direct project folders in ~/.claude
    if CLAUDE_WORKTREES_DIR.is_dir():
        for wt in _iter_agent_project_dirs(CLAUDE_WORKTREES_DIR, max_depth=2):
            rel_parts = wt.relative_to(CLAUDE_WORKTREES_DIR).parts
            parent_hint = rel_parts[0] if len(rel_parts) >= 2 else None
            _add(wt, 'claude-code', parent_hint=parent_hint)

    if CLAUDE_SCRATCH_DIR.is_dir():
        for wt in _iter_agent_project_dirs(CLAUDE_SCRATCH_DIR, max_depth=4):
            _add(wt, 'claude-scratch')

    if CLAUDE_DIR.is_dir():
        try:
            for child in sorted(CLAUDE_DIR.iterdir()):
                if not child.is_dir() or child.name.startswith('.') or child.name in CLAUDE_INTERNAL_DIRS:
                    continue
                if _looks_like_project(child):
                    _add(child, 'claude-code')
        except (PermissionError, OSError):
            pass

    # 4. Antigravity worktrees / scratch / playground
    for tag, root, depth in ANTIGRAVITY_AGENT_DIRS:
        if root.is_dir():
            for wt in _iter_agent_project_dirs(root, max_depth=depth):
                rel_parts = wt.relative_to(root).parts
                parent_hint = rel_parts[0] if len(rel_parts) >= 2 else None
                _add(wt, tag, parent_hint=parent_hint)

    # 5. Codex worktrees / projects and any direct project folders in ~/.codex
    for tag, root, depth in CODEX_AGENT_DIRS:
        if root.is_dir():
            for wt in _iter_agent_project_dirs(root, max_depth=depth):
                rel_parts = wt.relative_to(root).parts
                parent_hint = rel_parts[0] if len(rel_parts) >= 2 else None
                _add(wt, tag, parent_hint=parent_hint)

    if CODEX_DIR.is_dir():
        try:
            for child in sorted(CODEX_DIR.iterdir()):
                if not child.is_dir() or child.name.startswith('.') or child.name in CODEX_INTERNAL_DIRS:
                    continue
                if _looks_like_project(child):
                    _add(child, 'codex-agent')
        except (PermissionError, OSError):
            pass

    return _group_agent_projects(discovered)


def scan_home_folders(pinned_paths: List[str], cursor_recent: List[str],
                      seen_paths: Set[str]) -> List[Dict]:
    """Scan ~ for top-level directories, returning them as project entries."""
    home = Path.home()
    ignore_patterns = load_ignore_patterns()
    folders = []
    try:
        for item in sorted(home.iterdir()):
            if not item.is_dir() or item.name.startswith('.'):
                continue
            # Never include standard macOS / cloud system folders in any view.
            if item.name in COMMON_OSX_FOLDERS:
                continue
            if is_ignored_folder(item.name, ignore_patterns):
                continue
            before = len(folders)
            _append_scanned(folders, item, "HOME", pinned_paths, cursor_recent, seen_paths)
            for project in folders[before:]:
                project['is_common_osx'] = False
    except PermissionError:
        pass
    return folders


def load_pinned() -> List[str]:
    """Load list of pinned project paths."""
    if PINNED_FILE.exists():
        try:
            with open(PINNED_FILE, 'r') as f:
                return json.load(f)
        except:
            pass
    return []


def _read_vscdb_recent(db_path: Path) -> List[str]:
    """Read history.recentlyOpenedPathsList from a VS Code / Cursor / Antigravity IDE state.vscdb."""
    if not db_path.exists():
        return []
    paths: List[str] = []
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT value FROM ItemTable WHERE key = 'history.recentlyOpenedPathsList'"
            ).fetchone()
        finally:
            conn.close()
        if not row or not row[0]:
            return []
        data = json.loads(row[0])
        for entry in data.get("entries", []):
            uri = entry.get("folderUri") or (entry.get("workspace") or {}).get("configPath") or ""
            if uri.startswith("file://"):
                decoded = urllib.parse.unquote(uri[7:])
                if decoded and decoded not in paths:
                    paths.append(decoded)
    except Exception:
        pass
    return paths


def _read_storage_json_recent(storage_path: Path) -> List[str]:
    """Fallback reader for older VS Code / Cursor storage.json backupWorkspaces."""
    if not storage_path.exists():
        return []
    paths: List[str] = []
    try:
        with open(storage_path, 'r') as f:
            data = json.load(f)
        backup = data.get('backupWorkspaces', {})
        for folder in backup.get('folders', []):
            uri = folder.get('folderUri', '')
            if uri.startswith('file://'):
                decoded = urllib.parse.unquote(uri[7:])
                if decoded and decoded not in paths:
                    paths.append(decoded)
    except Exception:
        pass
    return paths


def load_editor_recent() -> List[str]:
    """Load recent workspaces from Antigravity IDE and Cursor (Antigravity first)."""
    recent_paths: List[str] = []
    seen: Set[str] = set()
    sources = [
        _read_vscdb_recent(ANTIGRAVITY_STATE_DB),
        _read_storage_json_recent(ANTIGRAVITY_STORAGE),
        _read_vscdb_recent(CURSOR_STATE_DB),
        _read_storage_json_recent(CURSOR_STORAGE),
    ]
    for batch in sources:
        for p in batch:
            if p not in seen:
                seen.add(p)
                recent_paths.append(p)
    return recent_paths


def load_cursor_recent() -> List[str]:
    """Backwards-compatible alias for load_editor_recent()."""
    return load_editor_recent()


def get_folder_mtime(path: Path) -> float:
    """Get the most recent modification time of a folder (checks common files)."""
    mtime = path.stat().st_mtime
    
    # Check some common files that indicate recent activity
    for fname in ['.git/HEAD', '.git/index', 'package.json', 'Cargo.toml', 
                  'pyproject.toml', 'requirements.txt', 'main.py', 'index.js']:
        fpath = path / fname
        if fpath.exists():
            try:
                file_mtime = fpath.stat().st_mtime
                mtime = max(mtime, file_mtime)
            except:
                pass
    
    return mtime


def _git(project_dir: Path, args: List[str], timeout: int = 5) -> Optional[str]:
    """Run a git command in project_dir, returning stdout or None on failure."""
    try:
        out = subprocess.run(
            ['git', '-C', str(project_dir), *args],
            capture_output=True, text=True, timeout=timeout,
        )
        if out.returncode == 0:
            return out.stdout
    except Exception:
        pass
    return None


def _load_vis_cache() -> Dict[str, str]:
    global _VIS_CACHE
    if _VIS_CACHE is None:
        _VIS_CACHE = {}
        if VISIBILITY_CACHE_FILE.exists():
            try:
                _VIS_CACHE = json.loads(VISIBILITY_CACHE_FILE.read_text())
            except Exception:
                _VIS_CACHE = {}
    return _VIS_CACHE


def _save_vis_cache():
    try:
        VISIBILITY_CACHE_FILE.write_text(json.dumps(_VIS_CACHE or {}, indent=2))
    except Exception:
        pass


def _parse_github_remote(url: str):
    """Return (owner, repo) for a GitHub remote URL, else (None, None)."""
    if not url:
        return None, None
    m = re.search(r'github\.com[:/]+([^/]+)/(.+?)(?:\.git)?/?$', url.strip())
    if m:
        return m.group(1), m.group(2)
    return None, None


def get_remote_visibility(owner: str, repo: str) -> str:
    """'public' | 'private' | 'unknown' for a GitHub repo (cached)."""
    cache = _load_vis_cache()
    key = f'{owner}/{repo}'
    if key in cache:
        return cache[key]
    result = 'unknown'
    try:
        req = urllib.request.Request(f'https://api.github.com/repos/{owner}/{repo}')
        req.add_header('Accept', 'application/vnd.github+json')
        req.add_header('User-Agent', 'kyProjects')
        token = os.getenv('GITHUB_TOKEN')
        if token:
            req.add_header('Authorization', f'token {token}')
        with urllib.request.urlopen(req, timeout=4) as resp:
            data = json.load(resp)
            result = 'private' if data.get('private') else 'public'
    except urllib.error.HTTPError as e:
        result = 'private' if e.code == 404 else 'unknown'
    except Exception:
        result = 'unknown'
    cache[key] = result
    _save_vis_cache()
    return result


def _inspect_git_marker(project_dir: Path):
    """Return ``(has_valid_git, is_orphaned_worktree)`` for ``project_dir``."""
    marker = project_dir / '.git'
    if not marker.exists():
        return False, False
    if marker.is_dir():
        return True, False
    # Worktrees / submodules use a `.git` file containing `gitdir: <path>`.
    try:
        raw = marker.read_text(encoding='utf-8', errors='ignore').strip()
        if raw.lower().startswith('gitdir:'):
            target = raw.split(':', 1)[1].strip()
            gitdir = Path(target) if os.path.isabs(target) else (project_dir / target)
            if gitdir.is_dir():
                return True, False
            return False, True
    except OSError:
        pass
    return False, True


def get_git_info(project_dir: Path) -> Dict:
    """Collect rich git status for a folder (or a file count if not a repo)."""
    info = {
        'is_repo': False,
        'orphaned_worktree': False,
        'last_commit_iso': None,
        'last_commit_rel': None,
        'last_commit_subject': None,
        'last_commit_ts': 0,
        'recent_subjects': [],
        'has_remote': False,
        'remote_url': None,
        'owner': None,
        'repo_name': None,
        'visibility': None,           # 'public' | 'private' | 'unknown'
        'current_branch': None,
        'branches': [],               # [{name, upstream, ahead, behind, gone, current}]
        'uncommitted': 0,
        'file_count': 0,
    }

    has_git, orphaned = _inspect_git_marker(project_dir)
    if not has_git:
        info['orphaned_worktree'] = orphaned
        # Not a live repo: report a top-level item count instead.
        try:
            info['file_count'] = len([e for e in os.listdir(project_dir) if e != '.DS_Store'])
        except Exception:
            info['file_count'] = 0
        return info

    info['is_repo'] = True

    # Last commit + recent subjects
    log1 = _git(project_dir, ['log', '-1', '--format=%cI%x1f%cr%x1f%s'])
    if log1 and log1.strip():
        parts = log1.strip().split('\x1f')
        if len(parts) >= 3:
            info['last_commit_iso'] = parts[0]
            info['last_commit_rel'] = parts[1]
            info['last_commit_subject'] = parts[2]
            try:
                info['last_commit_ts'] = datetime.fromisoformat(parts[0]).timestamp()
            except Exception:
                info['last_commit_ts'] = 0
    log5 = _git(project_dir, ['log', '-5', '--format=%s'])
    if log5:
        info['recent_subjects'] = [s for s in log5.strip().split('\n') if s][:5]

    # Remote origin + visibility
    remote = _git(project_dir, ['remote', 'get-url', 'origin'])
    if remote and remote.strip():
        info['has_remote'] = True
        info['remote_url'] = remote.strip()
        owner, repo = _parse_github_remote(remote.strip())
        if owner and repo:
            info['owner'] = owner
            info['repo_name'] = repo
            info['visibility'] = get_remote_visibility(owner, repo)

    # Local branches + tracking status vs upstream
    fmt = '%(HEAD)\t%(refname:short)\t%(upstream:short)\t%(upstream:track)'
    branches_out = _git(project_dir, ['for-each-ref', '--format=' + fmt, 'refs/heads'])
    if branches_out:
        for line in branches_out.splitlines():
            cols = (line.split('\t') + ['', '', '', ''])[:4]
            head, name, upstream, track = cols
            if not name:
                continue
            ahead = int(re.search(r'ahead (\d+)', track).group(1)) if 'ahead' in track else 0
            behind = int(re.search(r'behind (\d+)', track).group(1)) if 'behind' in track else 0
            current = head.strip() == '*'
            branch = {
                'name': name,
                'upstream': upstream or None,
                'ahead': ahead,
                'behind': behind,
                'gone': 'gone' in track,
                'current': current,
            }
            info['branches'].append(branch)
            if current:
                info['current_branch'] = name

    if not info['current_branch']:
        detached = _git(project_dir, ['rev-parse', '--short', 'HEAD'])
        if detached and detached.strip():
            info['current_branch'] = f"HEAD@{detached.strip()}"

    # Uncommitted changes
    status = _git(project_dir, ['status', '--porcelain'])
    if status is not None:
        info['uncommitted'] = len([l for l in status.splitlines() if l.strip()])

    return info


def find_all_projects() -> List[Dict]:
    """Scan CODING folder for all projects."""
    projects = []
    pinned_paths = load_pinned()
    cursor_recent = load_cursor_recent()
    seen_paths: Set[str] = set()
    
    # Scan main categories - only first level subfolders are projects
    for category in MAIN_CATEGORIES:
        cat_path = CODING_ROOT / category
        if not cat_path.exists():
            continue
        
        try:
            for project_folder in sorted(cat_path.iterdir()):
                if not project_folder.is_dir():
                    continue
                if project_folder.name in IGNORE_FOLDERS:
                    continue
                # A repo is one card. A plain folder that only holds repos
                # (not itself a repo) is replaced by those repos.
                _append_scanned(projects, project_folder, category, pinned_paths, cursor_recent, seen_paths)
        except PermissionError:
            pass
    
    # Scan root CODING folder for "OTHER" projects (first level only).
    # Skip entirely if ~/Coding was deleted or never created.
    if CODING_ROOT.is_dir():
        try:
            for item in CODING_ROOT.iterdir():
                if not item.is_dir():
                    continue
                if item.name in MAIN_CATEGORIES or item.name in IGNORE_FOLDERS:
                    continue

                _append_scanned(projects, item, "OTHER", pinned_paths, cursor_recent, seen_paths)
        except PermissionError:
            pass
    
    # Scan home directory for top-level folders (skips already-seen paths like ~/Coding).
    # Never in public mode: the home listing is private machine layout.
    if not PUBLIC_MODE:
        home_projects = scan_home_folders(pinned_paths, cursor_recent, seen_paths)
        projects.extend(home_projects)
        agent_projects = scan_agent_projects(list(projects), pinned_paths, cursor_recent, seen_paths)
        projects.extend(agent_projects)
    
    return projects


def create_project_entry(project_dir: Path, category: str, 
                        pinned_paths: List[str], cursor_recent: List[str]) -> Optional[Dict]:
    """Create a project entry dict from a folder."""
    try:
        if github_repos.name_is_hidden(project_dir.name):
            return None
        path_str = str(project_dir)
        
        # Try to load catalogue.json
        catalogue_path = project_dir / CATALOGUE_FILE
        metadata = {}
        if catalogue_path.exists():
            try:
                with open(catalogue_path, 'r', encoding='utf-8') as f:
                    metadata = json.load(f)
            except:
                pass
        
        # Get screenshot path
        screenshot_path = project_dir / SCREENSHOT_FILE
        screenshot_exists = screenshot_path.exists()
        
        # Get relative path for display
        try:
            rel_path = project_dir.relative_to(CODING_ROOT)
        except ValueError:
            try:
                rel_path = "~" / project_dir.relative_to(Path.home())
            except ValueError:
                rel_path = project_dir
        
        # Get modification time
        mtime = get_folder_mtime(project_dir)
        
        # Check if in Cursor's recent
        cursor_recent_idx = None
        for idx, rpath in enumerate(cursor_recent):
            if rpath == path_str:
                cursor_recent_idx = idx
                break

        # Determine whether this project has a launchable dev server
        # (explicit catalogue `server` block, or auto-detected).
        server_info = server_launcher.resolve_server(path_str)
        runnable = bool(server_info.get('available'))

        # Latest git activity (for Feed/Table views)
        git_info = get_git_info(project_dir)

        demo_url = (metadata.get('demoUrl') or metadata.get('homepage') or '').strip()

        project = {
            'id': metadata.get('id', project_dir.name),
            'title': metadata.get('title', project_dir.name),
            'oneLiner': metadata.get('oneLiner') or metadata.get('description', ''),
            'categories': metadata.get('categories', []),
            'tags': metadata.get('tags', []),
            'kind': metadata.get('kind', 'project'),
            'status': metadata.get('status', 'active'),
            'path': path_str,
            'rel_path': str(rel_path),
            'screenshot_path': str(screenshot_path) if screenshot_exists else None,
            'screenshot_url': metadata.get('screenshot'),
            'demo_url': demo_url,
            'homepage': demo_url,
            'category': category,
            'mtime': mtime,
            'has_catalogue': catalogue_path.exists(),
            'is_pinned': path_str in pinned_paths,
            'cursor_recent_idx': cursor_recent_idx,  # None if not in IDE recent
            'cursor_url': f"cursor://file/{project_dir}",
            'antigravity_url': f"antigravity-ide://file/{project_dir}",
            'runnable': runnable,
            'server_type': server_info.get('type') if runnable else None,
            'server_url': server_info.get('url') if runnable else None,
            'server_port': server_info.get('port') if runnable else None,
            'port_designated': bool((metadata.get('server') or {}).get('port')),
            'has_server_block': bool(metadata.get('server')),
            'description': metadata.get('description') or metadata.get('oneLiner') or '',
            'git': git_info,
            'last_commit_ts': git_info.get('last_commit_ts') or 0,
            'last_commit_rel': git_info.get('last_commit_rel'),
            'last_commit_subject': git_info.get('last_commit_subject'),
            'recent_subjects': git_info.get('recent_subjects', []),
        }
        
        return project
        
    except Exception as e:
        print(f"⚠️  Error processing {project_dir}: {e}")
        return None


def encode_image_to_base64(image_path: str) -> Optional[str]:
    """Convert image to base64 for embedding in HTML."""
    try:
        with open(image_path, 'rb') as f:
            encoded = base64.b64encode(f.read()).decode('utf-8')
            return f"data:image/png;base64,{encoded}"
    except:
        return None


def project_demo_url(project: Dict) -> str:
    """Return the project's live site / GitHub Pages URL (excluding plain github.com repo links)."""
    for key in ("demo_url", "homepage"):
        url = (project.get(key) or "").strip()
        if not url.startswith(("http://", "https://")):
            continue
        parsed = urllib.parse.urlparse(url)
        if parsed.netloc.lower() in ("github.com", "www.github.com"):
            continue
        return url
    return ""


def project_github_url(project: Dict) -> str:
    """Return the repository's GitHub URL if known."""
    url = (project.get("html_url") or "").strip()
    if url.startswith(("http://", "https://")):
        return url
    git = project.get("git") or {}
    owner = git.get("owner")
    repo = git.get("repo_name") or project.get("id")
    if owner and repo:
        return f"https://github.com/{owner}/{repo}"
    return ""


def public_open_url(project: Dict) -> str:
    """Best public link: live demo, else the GitHub repo."""
    for key in ("homepage", "html_url"):
        url = (project.get(key) or "").strip()
        if url.startswith(("http://", "https://")):
            return url
    git = project.get("git") or {}
    owner = git.get("owner")
    repo = git.get("repo_name") or project.get("id")
    if owner and repo:
        return f"https://github.com/{owner}/{repo}"
    rel = project.get("rel_path") or ""
    if "/" in rel:
        return f"https://github.com/{rel}"
    return ""


def _js_url(url: str) -> str:
    return (url or "").replace("\\", "\\\\").replace("'", "\\'")


def github_open_url(project: Dict) -> str:
    if PUBLIC_MODE:
        return public_open_url(project) or (project.get("html_url") or "")
    return project.get("html_url") or ""


def github_card_open_actions(project: Dict) -> str:
    """Action buttons on a GitHub card. Public pages omit clone (needs localhost)."""
    html_url = _js_url(github_open_url(project))
    if PUBLIC_MODE:
        return (
            f'<button class="action-btn both-btn" onclick="openGithub(\'{html_url}\', event)" '
            f'title="Open">↗ Open</button>'
        )
    clone_url = _js_url(project.get("clone_url") or "")
    name = (project.get("id") or "").replace("'", "\\'")
    demo_url = project_demo_url(project)
    live_btn = (
        f'<a class="action-btn live-btn" href="{html.escape(demo_url, quote=True)}" '
        f'target="_blank" rel="noopener" onclick="event.stopPropagation()" '
        f'title="Open live site: {html.escape(demo_url, quote=True)}">🌐</a>'
        if demo_url else ''
    )
    return (
        f'<button class="action-btn clone-btn" data-act="clone" onclick="cloneRepo(\'{clone_url}\', \'{name}\', event)" '
        f'title="Clone into ~/{name} and open in editor">⬇ Clone</button>'
        f'<button class="action-btn gen-btn" data-act="setup" onclick="cloneRepoSetup(\'{clone_url}\', \'{name}\', event)" '
        f'title="Clone, then auto-generate catalogue.json + screenshot.png locally">⬇✨</button>'
        f'{live_btn}'
        f'<button class="action-btn both-btn" data-act="github" onclick="openGithub(\'{html_url}\', event)" '
        f'title="Open on GitHub">↗</button>'
    )


def _local_screenshot_src(file_path: str) -> Optional[str]:
    """Serve a local image via the dashboard server instead of inlining base64.

    Embedding every screenshot.png as a data URI made dashboard.html tens of
    megabytes, which broke Chrome's PWA install and made the page crawl.
    """
    if file_path and os.path.isfile(file_path):
        return '/screenshot-file?file=' + urllib.parse.quote(file_path, safe='')
    return None


def resolve_screenshot_src(project: Dict) -> Optional[str]:
    """Return a value usable as an <img src> for a project card.

    Order of preference:
      1. A physical file (local screenshot.png or a downloaded GitHub asset).
         Local dashboard uses /screenshot-file so HTML stays small enough
         for the PWA. Public mode skips local files and hotlinks instead.
      2. The catalogue.json `screenshot` field (the same field the homepage
         uses). Absolute http(s)/data URLs are used as-is; relative paths like
         `./screenshot.png` are resolved against the repo's raw URL (for remote
         GitHub repos) or the local project dir (for local projects).
    Returns None if nothing usable is found.
    """
    # 1) Physical file: local screenshot.png or a downloaded gh_assets/*.png
    # Public dashboard hotlinks instead of embedding (keeps the Pages file small).
    file_path = project.get('screenshot_path')
    if file_path and not PUBLIC_MODE:
        served = _local_screenshot_src(file_path)
        if served:
            return served

    # 2) Fall back to the catalogue `screenshot` field
    url = (project.get('screenshot_url') or '').strip()
    if not url and project.get('has_catalogue') and project.get('raw_base'):
        url = './screenshot.png'
    if not url:
        return None
    if url.startswith(('http://', 'https://', 'data:')):
        return url

    # Relative path (e.g. "./screenshot.png" or "assets/shot.png")
    rel = url.lstrip('/')
    if rel.startswith('./'):
        rel = rel[2:]

    if project.get('source') == 'github':
        # Resolve against the repo's raw.githubusercontent.com base
        base = project.get('raw_base')
        if base:
            return base.rstrip('/') + '/' + rel
        return None

    # Local project: resolve relative to the project folder
    if PUBLIC_MODE:
        return None
    proj_path = project.get('path')
    if proj_path:
        return _local_screenshot_src(os.path.join(proj_path, rel))
    return None


def render_git_status(project: Dict) -> str:
    """Compact one-line git status used on grid/feed cards."""
    g = project.get('git') or {}
    demo_url = project_demo_url(project)
    live_pill = (
        f'<a class="git-pill live-link" href="{html.escape(demo_url, quote=True)}" '
        f'target="_blank" rel="noopener" onclick="event.stopPropagation()" '
        f'title="Open live site: {html.escape(demo_url, quote=True)}">↗ Live</a>'
        if demo_url else ''
    )
    if project.get('source') == 'github':
        vis = g.get('visibility')
        vis_pill = ('<span class="git-pill pub" title="public on GitHub">🌐 public</span>'
                    if vis == 'public' else
                    '<span class="git-pill priv" title="private on GitHub">🔒 private</span>')
        date = (f'<span class="git-pill date" title="last pushed">{html.escape(g.get("last_commit_rel") or "")}</span>'
                if g.get('last_commit_rel') else '')
        lang = (f'<span class="git-pill">{html.escape(project.get("language"))}</span>'
                if project.get('language') else '')
        return ('<div class="gitline">'
                '<span class="git-pill cloud" title="on GitHub, not cloned locally">☁ GitHub</span>'
                f'{vis_pill}{live_pill}{lang}{date}</div>')
    extra_pills = []
    if project.get('agent_count', 0) > 1:
        extra_pills.append(
            f'<span class="git-pill agent-count" title="Grouped agent worktrees">{project["agent_count"]} worktrees</span>'
        )
    if project.get('is_stale'):
        age = html.escape(project.get('age_label') or 'stale')
        extra_pills.append(
            f'<span class="git-pill stale" title="Last modified over {AGENT_STALE_DAYS} days ago with no uncommitted changes">⏳ stale · {age}</span>'
        )
    extra_html = ''.join(extra_pills)

    if not g.get('is_repo'):
        n = g.get('file_count', 0)
        orphan = (
            '<span class="git-pill dirty" title="Git worktree whose parent .git entry was removed — check for unmerged files">⚠ orphaned</span>'
            if g.get('orphaned_worktree') else ''
        )
        return f'<div class="gitline not-repo">{extra_html}{orphan}<span class="git-pill files">📁 {n} item{"" if n == 1 else "s"}</span></div>'

    parts = []
    cur = next((b for b in g.get('branches', []) if b.get('current')), None)
    branch = g.get('current_branch') or (g['branches'][0]['name'] if g.get('branches') else '')
    if branch:
        parts.append(f'<span class="git-pill branch" title="current branch">⎇ {html.escape(branch)}</span>')
    if cur:
        if cur.get('ahead'):
            parts.append(f'<span class="git-pill ahead" title="commits ahead of origin">↑{cur["ahead"]}</span>')
        if cur.get('behind'):
            parts.append(f'<span class="git-pill behind" title="commits behind origin">↓{cur["behind"]}</span>')
    unc = g.get('uncommitted', 0)
    if unc:
        parts.append(f'<span class="git-pill dirty" title="uncommitted files">●{unc}</span>')
    else:
        parts.append('<span class="git-pill clean" title="working tree clean">✓</span>')
    if not g.get('has_remote'):
        parts.append('<span class="git-pill no-remote" title="no remote origin">⊘ local</span>')
    elif g.get('visibility') == 'public':
        parts.append('<span class="git-pill pub" title="public on remote">🌐 public</span>')
    elif g.get('visibility') == 'private':
        parts.append('<span class="git-pill priv" title="private on remote">🔒 private</span>')
    else:
        parts.append('<span class="git-pill remote" title="has remote origin">⬆ remote</span>')
    if g.get('last_commit_rel'):
        parts.append(f'<span class="git-pill date" title="last commit">{html.escape(g["last_commit_rel"])}</span>')
    if live_pill:
        parts.append(live_pill)
    return '<div class="gitline">' + extra_html + ''.join(parts) + '</div>'


def render_agent_group_list(project: Dict) -> str:
    """Collapsible list of individual worktrees inside a prefix-grouped agent card."""
    items = project.get('agent_group_items') or []
    if len(items) <= 1:
        return ''
    rows = []
    for item in items:
        epath = item['path'].replace("'", "\\'").replace('"', '\\"')
        name = html.escape(item['name'])
        age = html.escape(item.get('age_label') or '')
        run_btn = (
            f'<button class="wt-run" onclick="launchApp(\'{epath}\', event)" title="Run server">▶</button>'
            if item.get('runnable') else ''
        )
        rows.append(
            f'<li>'
            f'<button class="wt-open" onclick="openProject(\'{epath}\', event)" title="Open {html.escape(item.get("rel_path", ""), quote=True)}">'
            f'<span class="wt-name">{name}</span><span class="wt-age">{age}</span>'
            f'</button>{run_btn}'
            f'</li>'
        )
    return (
        f'<details class="agent-wt-list" onclick="event.stopPropagation()">'
        f'<summary>{len(items)} worktrees</summary>'
        f'<ul>{"".join(rows)}</ul></details>'
    )


def render_git_branches(project: Dict) -> str:
    """Collapsible per-branch tracking detail (Feed view)."""
    g = project.get('git') or {}
    branches = g.get('branches') or []
    if not g.get('is_repo') or not branches:
        return ''
    items = []
    for b in branches:
        if b.get('gone'):
            sync = '<span class="b-gone">upstream gone</span>'
        elif b.get('upstream'):
            bits = []
            if b.get('ahead'):
                bits.append(f'↑{b["ahead"]}')
            if b.get('behind'):
                bits.append(f'↓{b["behind"]}')
            sync = ' '.join(bits) if bits else '<span class="b-ok">up to date</span>'
        else:
            sync = '<span class="b-noup">no upstream</span>'
        name = html.escape(b['name'])
        label = f'<b>{name}</b>' if b.get('current') else name
        items.append(f'<li>{label} <span class="b-sync">{sync}</span></li>')
    return (
        f'<details class="feed-branches"><summary>{len(branches)} branch'
        f'{"" if len(branches) == 1 else "es"}</summary><ul>{"".join(items)}</ul></details>'
    )


def render_port(project: Dict) -> str:
    """Port pill: number, designated/auto, conflict warning, live state via JS."""
    port = project.get('server_port')
    if not port:
        return ''
    conflict = project.get('port_conflict')
    designated = project.get('port_designated')
    classes = 'port-pill'
    classes += ' conflict' if conflict else (' designated' if designated else ' auto')
    if conflict:
        title = 'Port conflict — another project also uses this port'
    elif designated:
        title = 'Designated port (from catalogue.json)'
    else:
        title = 'Auto-detected port'
    warn = '⚠ ' if conflict else ''
    return f'<span class="{classes}" data-port="{port}" title="{title}">{warn}:{port}</span>'


def generate_github_card_html(project: Dict) -> str:
    """Card for a GitHub repo that is not cloned locally."""
    img_tag = '<div class="no-screenshot">☁</div>'
    src = resolve_screenshot_src(project)
    if src:
        img_tag = f'<img src="{html.escape(src, quote=True)}" alt="" class="screenshot" loading="lazy">'
    title = html.escape(project['title'])
    one_liner = html.escape(project.get('oneLiner') or 'No description')
    full = html.escape(project.get('rel_path', ''))
    html_url = _js_url(github_open_url(project))
    git_status_html = render_git_status(project)
    search_str = html.escape(
        f"{project['title']} {one_liner} {full} {' '.join(project.get('tags', []))} github {project.get('sorter_group','')}",
        quote=True,
    )
    cat_badge = ('<span class="badge cat-github">GitHub</span>')
    actions = github_card_open_actions(project)
    return f'''
    <div class="project-card github-card searchable" {item_filter_attrs(project)}
         data-search="{search_str}"
         data-name="{html.escape(project['title'].lower(), quote=True)}"
         data-mtime="{project.get('mtime', 0)}" data-commit="{project.get('last_commit_ts', 0)}"
         data-runnable="false" data-port="">
        <div class="screenshot-container" onclick="openGithub('{html_url}', event)">
            {img_tag}
            <div class="badges">{cat_badge}</div>
            <div class="card-actions">
                {actions}
            </div>
        </div>
        <div class="project-info" onclick="openGithub('{html_url}', event)">
            <h3>{title}</h3>
            <p class="one-liner">{one_liner}</p>
            {git_status_html}
        </div>
    </div>
    '''


def generate_card_html(project: Dict, compact: bool = False, show_category: bool = False, extra_attrs: str = '') -> str:
    """Generate HTML for a single project card."""
    if project.get('source') == 'github':
        return generate_github_card_html(project)
    # Get screenshot
    img_tag = '<div class="no-screenshot">📁</div>'
    src = resolve_screenshot_src(project)
    if src:
        img_tag = f'<img src="{html.escape(src, quote=True)}" alt="{html.escape(project["title"], quote=True)}" class="screenshot" loading="lazy">'
    
    # Build tags HTML
    tags_html = ""
    if project['tags'] and not compact:
        tags_html = '<div class="tags">' + ''.join([f'<span class="tag">{tag}</span>' for tag in project['tags'][:3]]) + '</div>'
    
    # Pin button
    pin_icon = "📌" if project['is_pinned'] else "📍"
    pin_class = "pinned" if project['is_pinned'] else ""
    
    # Catalogue indicator
    catalogue_badge = '<span class="badge catalogue">📋</span>' if project['has_catalogue'] else ''

    # Runnable-server indicator + action buttons
    server_badge = ''
    server_actions = ''
    if project.get('runnable'):
        stype = project.get('server_type') or 'server'
        server_badge = f'<span class="badge server" title="{stype} server available">▶</span>'
    
    # Category badge for recent view (color-coded)
    cat_class = f'cat-{project["category"].lower()}'
    category_badge = f'<span class="badge {cat_class}">{project["category"]}</span>' if show_category else ''
    
    # Escape quotes in path for JavaScript
    escaped_path = project['path'].replace("'", "\\'").replace('"', '\\"')

    if not compact:
        btns = []
        if project.get('runnable'):
            stype = project.get('server_type') or 'server'
            btns.append(f'<button class="action-btn run-btn" onclick="launchApp(\'{escaped_path}\', event)" title="Run {stype} server">▶ Run</button>')
            btns.append(f'<button class="action-btn both-btn" onclick="openBoth(\'{escaped_path}\', event)" title="Open in editor and run the app">🚀</button>')
        demo_url = project_demo_url(project)
        if demo_url:
            btns.append(
                f'<a class="action-btn live-btn" href="{html.escape(demo_url, quote=True)}" '
                f'target="_blank" rel="noopener" onclick="event.stopPropagation()" '
                f'title="Open live site: {html.escape(demo_url, quote=True)}">🌐</a>'
            )
        missing_cat = not project.get('has_catalogue')
        missing_shot = (not project.get('screenshot_path')) and project.get('runnable')
        if missing_cat and missing_shot:
            btns.append(f'<button class="action-btn gen-btn" data-act="both" onclick="autogenBoth(\'{escaped_path}\', event)" title="Auto-generate catalogue.json + screenshot.png">✨</button>')
        else:
            if missing_cat:
                btns.append(f'<button class="action-btn gen-btn" data-act="catalogue" onclick="autogenCatalogue(\'{escaped_path}\', event)" title="Create catalogue.json">＋📋</button>')
            if missing_shot:
                btns.append(f'<button class="action-btn gen-btn" data-act="screenshot" onclick="autogenScreenshot(\'{escaped_path}\', event)" title="Capture screenshot.png">📸</button>')
        git = project.get('git') or {}
        if git.get('is_repo') and git.get('uncommitted'):
            btns.append(f'<button class="action-btn sync-btn" data-act="commit" onclick="commitNow(\'{escaped_path}\', event)" title="Commit and push uncommitted files">⬆</button>')
        if not git.get('has_remote'):
            btns.append(f'<button class="action-btn pub-btn" data-act="publish" onclick="publishNow(\'{escaped_path}\', event)" title="Publish to GitHub with recommended defaults">🐙</button>')
        if btns:
            server_actions = '<div class="card-actions">' + ''.join(btns) + '</div>'

    card_class = "project-card compact" if compact else "project-card"
    
    # One-liner or fallback
    one_liner = project['oneLiner'] or 'No description'
    
    extra = f' {extra_attrs}' if extra_attrs else ''
    search_str = html.escape(
        f"{project['title']} {one_liner} {project.get('rel_path','')} "
        f"{' '.join(project.get('tags', []))} {project.get('category','')} {project.get('sorter_group','')}",
        quote=True,
    )
    name_key = html.escape(project['title'].lower(), quote=True)
    git_status_html = render_git_status(project)
    agent_group_html = '' if compact else render_agent_group_list(project)
    port_badge = render_port(project)
    data_attrs = (
        f'{item_filter_attrs(project)} '
        f'data-name="{name_key}" '
        f'data-mtime="{project.get("mtime", 0)}" '
        f'data-commit="{project.get("last_commit_ts", 0)}" '
        f'data-runnable="{str(project.get("runnable", False)).lower()}" '
        f'data-port="{project.get("server_port") or ""}"'
    )
    return f'''
    <div class="{card_class} {pin_class} searchable" data-path="{project['path']}" data-id="{project['id']}" data-search="{search_str}" {data_attrs}{extra}>
        <div class="screenshot-container" onclick="openProject('{escaped_path}', event)">
            {img_tag}
            <div class="badges">{catalogue_badge}{server_badge}{category_badge}{port_badge}</div>
            {server_actions}
        </div>
        <div class="project-info" onclick="openProject('{escaped_path}', event)">
            <h3>{project['title']}</h3>
            <p class="one-liner">{one_liner}</p>
            {git_status_html}
            {agent_group_html}
            {f'<p class="project-path">{project["rel_path"]}</p>' if not compact else ''}
            {tags_html}
        </div>
        <button class="manage-btn" onclick="openManage('{escaped_path}', event)" title="Manage project (publish, catalogue, screenshot)">⚙</button>
        <button class="pin-btn {pin_class}" onclick="togglePin('{escaped_path}', event)" title="{'Unpin' if project['is_pinned'] else 'Pin'} this project">
            {pin_icon}
        </button>
    </div>
    '''


def generate_home_folders_html(home_projects: List[Dict]) -> str:
    """Generate the Home Folders row with toggle for common macOS folders."""
    if not home_projects:
        return ''

    custom = [p for p in home_projects if not p.get('is_common_osx')]
    common = [p for p in home_projects if p.get('is_common_osx')]
    sorted_projects = custom + common

    cards_html = ''.join(
        generate_card_html(p, show_category=False, extra_attrs='data-osx="true"' if p.get('is_common_osx') else '')
        for p in sorted_projects
    )
    total = len(home_projects)
    hidden = len(common)

    return f'''
        <div class="category-row row-home" id="category-home">
            <div class="row-header">
                <h2 class="cat-home">🏠 Home Folders</h2>
                <span class="count">{total} folders</span>
                <label class="toggle-label">
                    <input type="checkbox" id="showOsxFolders" onchange="toggleOsxFolders(this.checked)">
                    <span class="toggle-switch"></span>
                    <span class="toggle-text">Show system folders ({hidden})</span>
                </label>
            </div>
            <div class="row-content" id="homeFoldersContent">
                {cards_html}
            </div>
        </div>
    '''


ROW_DOTS = [
    "#667eea", "#48bb78", "#ed8936", "#9f7aea",
    "#e53e3e", "#38b2ac", "#4fd1c5", "#d69e2e",
]


def generate_group_rows_html(projects: List[Dict], group_data: Dict) -> str:
    """Netflix-style rows from sorter.html categories, in saved column order."""
    columns = [c for c in (group_data.get("columns") or []) if c.get("id")]
    if not columns:
        return ""

    by_gid: Dict[str, List[Dict]] = {}
    unassigned: List[Dict] = []
    for p in projects:
        gid = str(p.get("sorter_group_id") or "")
        if gid:
            by_gid.setdefault(gid, []).append(p)
        else:
            unassigned.append(p)

    if unassigned:
        by_gid.setdefault("general", []).extend(unassigned)

    def render_row(col, idx, locked=False):
        cid = str(col.get("id"))
        items = by_gid.get(cid) or []
        if not items:
            return ""
        items = order_projects_by_names(items, col.get("names") or [])
        title = (col.get("title") or "Untitled").strip() or "Untitled"
        cards = "".join(generate_card_html(p, show_category=False) for p in items)
        dot = ROW_DOTS[idx % len(ROW_DOTS)]
        stripe = "row-even" if idx % 2 == 0 else "row-odd"
        safe_id = html.escape(cid, quote=True)
        handle = (
            ""
            if locked
            else '<span class="row-handle" draggable="true" title="Drag to reorder this category">⋮⋮</span>'
        )
        locked_attr = ' data-locked="1"' if locked else ""
        return (
            f'''<div class="category-row {stripe}" data-group-id="{safe_id}"{locked_attr}>
            <div class="row-header">
                {handle}
                <h2 style="--dot:{dot}">{html.escape(title)}</h2>
                <span class="count">{len(items)}</span>
            </div>
            <div class="row-content">{cards}</div>
        </div>'''
        )

    rows = []
    idx = 0
    general_col = None
    for col in columns:
        if str(col.get("id")) == "general":
            general_col = col
            continue
        html_row = render_row(col, idx)
        if html_row:
            rows.append(html_row)
            idx += 1
    if general_col:
        html_row = render_row(general_col, idx, locked=True)
        if html_row:
            rows.append(html_row)

    if not rows:
        return ""
    return f'<div class="categories-container" id="groupRows">{"".join(rows)}</div>'


def generate_feed_card_html(project: Dict) -> str:
    """A large, social-feed-style card with description + latest git changes."""
    img_tag = '<div class="no-screenshot">📁</div>'
    src = resolve_screenshot_src(project)
    if src:
        img_tag = f'<img src="{html.escape(src, quote=True)}" alt="" class="feed-screenshot" loading="lazy">'

    escaped_path = project['path'].replace("'", "\\'").replace('"', '\\"')
    title = html.escape(project['title'])
    desc = html.escape(project.get('description') or project.get('oneLiner') or 'No description')
    cat = project['category']
    cat_label = html.escape(cat)
    git = project.get('git') or {}

    if git.get('last_commit_subject'):
        commit_html = (
            f'<div class="feed-commit">'
            f'<span class="commit-label">latest</span>'
            f'<span class="commit-subject">{html.escape(git["last_commit_subject"])}</span>'
            f'<span class="commit-date">{html.escape(git.get("last_commit_rel") or "")}</span>'
            f'</div>'
        )
    elif project.get('mtime'):
        mod = datetime.fromtimestamp(project['mtime']).strftime('%b %d, %Y')
        commit_html = (
            f'<div class="feed-commit"><span class="commit-label">modified</span>'
            f'<span class="commit-date">{mod}</span></div>'
        )
    else:
        commit_html = ''

    subs = git.get('recent_subjects') or []
    changes_html = ''
    if len(subs) > 1:
        items = ''.join(f'<li>{html.escape(s)}</li>' for s in subs)
        changes_html = (
            f'<details class="feed-changes"><summary>{len(subs)} recent changes</summary>'
            f'<ul>{items}</ul></details>'
        )

    tags_html = ''
    if project.get('tags'):
        tags_html = '<div class="feed-tags">' + ''.join(
            f'<span class="tag">{html.escape(t)}</span>' for t in project['tags'][:5]
        ) + '</div>'

    actions = ''
    if project.get('runnable'):
        stype = project.get('server_type') or 'server'
        actions = (
            f'<button class="action-btn run-btn" onclick="launchApp(\'{escaped_path}\', event)" title="Run {stype} server">▶ Run</button>'
            f'<button class="action-btn both-btn" onclick="openBoth(\'{escaped_path}\', event)" title="Open in editor + run app">🚀 Both</button>'
        )
    demo_url = project_demo_url(project)
    if demo_url:
        actions += (
            f'<a class="action-btn live-btn" href="{html.escape(demo_url, quote=True)}" '
            f'target="_blank" rel="noopener" onclick="event.stopPropagation()" '
            f'title="Open live site: {html.escape(demo_url, quote=True)}">🌐 Live</a>'
        )
    missing_cat = not project.get('has_catalogue')
    missing_shot = (not project.get('screenshot_path')) and project.get('runnable')
    if missing_cat and missing_shot:
        actions += f'<button class="action-btn gen-btn" data-act="both" onclick="autogenBoth(\'{escaped_path}\', event)" title="Auto-generate catalogue + screenshot">✨ Generate</button>'
    else:
        if missing_cat:
            actions += f'<button class="action-btn gen-btn" data-act="catalogue" onclick="autogenCatalogue(\'{escaped_path}\', event)" title="Create catalogue.json">＋ Catalogue</button>'
        if missing_shot:
            actions += f'<button class="action-btn gen-btn" data-act="screenshot" onclick="autogenScreenshot(\'{escaped_path}\', event)" title="Capture screenshot.png">📸 Screenshot</button>'
    git = project.get('git') or {}
    if git.get('is_repo') and git.get('uncommitted'):
        actions += f'<button class="action-btn sync-btn" data-act="commit" onclick="commitNow(\'{escaped_path}\', event)" title="Commit and push uncommitted files">⬆ Commit</button>'
    if not git.get('has_remote'):
        actions += f'<button class="action-btn pub-btn" data-act="publish" onclick="publishNow(\'{escaped_path}\', event)" title="Publish to GitHub with recommended defaults">🐙 Publish</button>'

    search_str = html.escape(
        f"{project['title']} {desc} {project.get('rel_path','')} "
        f"{' '.join(project.get('tags', []))} {cat} {project.get('sorter_group','')}",
        quote=True,
    )
    git_status_html = render_git_status(project)
    git_branches_html = render_git_branches(project)
    agent_group_html = render_agent_group_list(project)
    port_badge = render_port(project)
    group = project.get("sorter_group") or ""
    group_chip = (
        f'<span class="chip chip-group">{html.escape(group)}</span>' if group else ""
    )
    return f'''
    <article class="feed-card searchable" {item_filter_attrs(project)} data-search="{search_str}" data-port="{project.get('server_port') or ''}">
        <div class="feed-thumb" onclick="openProject('{escaped_path}', event)">{img_tag}</div>
        <div class="feed-body">
            <div class="feed-head">
                <span class="chip chip-{cat.lower()}">{cat_label}</span>
                {group_chip}
                <h3 onclick="openProject('{escaped_path}', event)">{title}</h3>
                {port_badge}
            </div>
            <p class="feed-desc">{desc}</p>
            {commit_html}
            {git_status_html}
            {agent_group_html}
            {git_branches_html}
            {changes_html}
            {tags_html}
            <div class="feed-actions">
                <button class="action-btn open-btn" onclick="openProject('{escaped_path}', event)">Open in Antigravity IDE</button>
                {actions}
                <button class="action-btn manage-inline" onclick="openManage('{escaped_path}', event)" title="Manage">⚙ Manage</button>
                <span class="feed-path">{html.escape(project.get('rel_path',''))}</span>
            </div>
        </div>
    </article>
    '''


def generate_github_feed_card_html(project: Dict) -> str:
    """Feed card for a GitHub repo that isn't cloned locally."""
    img_tag = '<div class="no-screenshot">☁</div>'
    src = resolve_screenshot_src(project)
    if src:
        img_tag = f'<img src="{html.escape(src, quote=True)}" alt="" class="feed-screenshot" loading="lazy">'
    title = html.escape(project['title'])
    desc = html.escape(project.get('description') or project.get('oneLiner') or 'No description')
    html_url = _js_url(github_open_url(project))
    git_status_html = render_git_status(project)
    search_str = html.escape(
        f"{project['title']} {desc} {project.get('rel_path','')} github {project.get('sorter_group','')}", quote=True)
    group = project.get("sorter_group") or ""
    group_chip = (
        f'<span class="chip chip-group">{html.escape(group)}</span>' if group else ""
    )
    actions = github_card_open_actions(project)
    return f'''
    <article class="feed-card github-card searchable" {item_filter_attrs(project)} data-search="{search_str}">
        <div class="feed-thumb" onclick="openGithub('{html_url}', event)">{img_tag}</div>
        <div class="feed-body">
            <div class="feed-head">
                <span class="chip chip-github">GitHub</span>
                {group_chip}
                <h3 onclick="openGithub('{html_url}', event)">{title}</h3>
            </div>
            <p class="feed-desc">{desc}</p>
            {git_status_html}
            <div class="feed-actions">
                {actions}
                <span class="feed-path">{html.escape(project.get('rel_path',''))}</span>
            </div>
        </div>
    </article>
    '''


def generate_feed_html(projects: List[Dict]) -> str:
    """Feed view: single column, most recent activity first (pinned float up)."""
    def recency(p):
        return max(p.get('last_commit_ts') or 0, p.get('mtime') or 0)
    ordered = sorted(projects, key=lambda p: (p.get('is_pinned', False), recency(p)), reverse=True)
    cards = ''.join(
        generate_github_feed_card_html(p) if p.get('source') == 'github'
        else generate_feed_card_html(p)
        for p in ordered
    )
    return f'<div class="feed-container">{cards}</div>'


def _disabled_tbl_btn(cls: str, icon: str, tip: str, act: str = "") -> str:
    act_attr = f' data-act="{act}"' if act else ''
    return (
        f'<button type="button" class="action-btn {cls} tbl-run is-disabled"{act_attr} disabled '
        f'aria-disabled="true" onclick="event.stopPropagation()" '
        f'title="{html.escape(tip, quote=True)}">{icon}</button>'
    )


def _github_table_row(p: Dict, columns: Optional[List[Dict]] = None) -> str:
    """A table row for a GitHub repo that isn't cloned locally."""
    title = html.escape(p['title'])
    html_url = _js_url(github_open_url(p))
    private = p.get('private')
    remote = '🔒 private' if private else '🌐 public'
    remote_sort = 2 if private else 3
    commit_ts = p.get('last_commit_ts') or 0
    commit_rel = html.escape(p.get('last_commit_rel') or '')
    has_cat = p.get('has_catalogue')
    has_shot = bool(p.get('screenshot_path') or p.get('screenshot_url') or p.get('has_catalogue'))
    cat_cell = '<span class="has-yes">✓</span>' if has_cat else '<span class="has-no">—</span>'
    shot_cell = '<span class="has-yes">✓</span>' if has_shot else '<span class="has-no">—</span>'
    if PUBLIC_MODE:
        actions = github_card_open_actions(p)
    else:
        clone_url = _js_url(p.get("clone_url") or "")
        name = (p.get("id") or "").replace("'", "\\'")
        demo_url = project_demo_url(p)
        if demo_url:
            live_btn = (
                f'<a class="action-btn live-btn tbl-run" data-act="live" href="{html.escape(demo_url, quote=True)}" '
                f'target="_blank" rel="noopener" onclick="event.stopPropagation()" '
                f'title="Open live site: {html.escape(demo_url, quote=True)}">🌐</a>'
            )
        else:
            live_btn = _disabled_tbl_btn('live-btn', '🌐', 'No live demo URL configured', 'live')
        actions = (
            '<div class="tbl-acts">'
            f'<button type="button" class="action-btn clone-btn tbl-run" data-act="clone" onclick="cloneRepo(\'{clone_url}\', \'{name}\', event)" '
            f'title="Clone into ~/{name} and open in editor">⬇</button>'
            f'<button type="button" class="action-btn gen-btn tbl-run" data-act="setup" onclick="cloneRepoSetup(\'{clone_url}\', \'{name}\', event)" '
            f'title="Clone, then auto-generate catalogue.json + screenshot.png locally">✨</button>'
            + _disabled_tbl_btn('run-btn', '▶', 'Clone repo first to run locally', 'run')
            + live_btn
            + f'<button type="button" class="action-btn both-btn tbl-run" data-act="github" onclick="openGithub(\'{html_url}\', event)" '
            f'title="Open on GitHub">↗</button>'
            + _disabled_tbl_btn('manage-inline', '⚙', 'Clone repo first to manage', 'manage')
            + _disabled_tbl_btn('gen-btn', '📋', 'Clone repo first to create catalogue.json', 'catalogue')
            + _disabled_tbl_btn('gen-btn', '📸', 'Clone repo first to capture screenshot.png', 'screenshot')
            + _disabled_tbl_btn('sync-btn', '⬆', 'Clone repo first to commit', 'commit')
            + _disabled_tbl_btn('pub-btn', '🐙', 'Already on GitHub', 'publish')
            + '</div>'
        )
    group = p.get("sorter_group") or ""
    search_str = html.escape(f"{p['title']} {p.get('rel_path','')} github {group}", quote=True)
    return f'''<tr class="table-row github-row searchable" {item_filter_attrs(p)} data-search="{search_str}" onclick="openGithub('{html_url}', event)">
        <td class="td-title col-project">{title} <span class="gh-tag">☁</span></td>
        <td class="col-category"><span class="chip chip-github">GitHub</span></td>
        <td class="col-group" data-sort="{html.escape(group.lower())}" onclick="event.stopPropagation()">{group_select_html(p, columns or [])}</td>
        <td class="td-branch col-branch" data-sort="">—</td>
        <td data-sort="-1" class="td-mono col-sync">—</td>
        <td data-sort="-1" class="td-mono col-dirty">—</td>
        <td class="col-remote" data-sort="{remote_sort}">{remote}</td>
        <td class="col-commit" data-sort="{commit_ts}">{commit_rel}</td>
        <td class="col-modified" data-sort="{p.get('mtime', 0)}">{datetime.fromtimestamp(p['mtime']).strftime('%Y-%m-%d') if p.get('mtime') else ''}</td>
        <td class="col-status">{html.escape(p.get('status') or '')}</td>
        <td data-sort="0" class="td-port col-port">—</td>
        <td data-sort="{1 if has_cat else 0}" class="td-has col-cat">{cat_cell}</td>
        <td data-sort="{1 if has_shot else 0}" class="td-has col-shot">{shot_cell}</td>
        <td class="td-run col-actions" data-sort="0">{actions}</td>
    </tr>'''


def generate_table_html(projects: List[Dict], columns: Optional[List[Dict]] = None) -> str:
    """Sortable, Gmail-style table view."""
    columns = columns or []
    def recency(p):
        return max(p.get('last_commit_ts') or 0, p.get('mtime') or 0)
    ordered = sorted(projects, key=recency, reverse=True)

    rows = ''
    for p in ordered:
        if p.get('source') == 'github':
            rows += _github_table_row(p, columns)
            continue
        escaped_path = p['path'].replace("'", "\\'").replace('"', '\\"')
        title = html.escape(p['title'])
        cat = p['category']
        g = p.get('git') or {}
        is_repo = bool(g.get('is_repo'))
        commit_ts = p.get('last_commit_ts') or 0
        commit_rel = html.escape(p.get('last_commit_rel') or ('' if is_repo else '—'))
        mtime = p.get('mtime') or 0
        mod = datetime.fromtimestamp(mtime).strftime('%Y-%m-%d') if mtime else ''
        status = html.escape(p.get('status') or '')

        # Git dimension cells
        cur = next((b for b in g.get('branches', []) if b.get('current')), None)
        if is_repo:
            branch = html.escape(g.get('current_branch') or '')
        elif g.get('orphaned_worktree'):
            branch = '⚠ orphaned'
        else:
            branch = '—'
        if cur and (cur.get('ahead') or cur.get('behind')):
            sync = f'↑{cur.get("ahead",0)} ↓{cur.get("behind",0)}'
            sync_sort = cur.get('ahead', 0) + cur.get('behind', 0)
        elif is_repo:
            sync = '✓' if g.get('has_remote') else '—'
            sync_sort = 0
        else:
            sync = '—'
            sync_sort = -1
        if is_repo:
            dirty = g.get('uncommitted', 0)
            dirty_disp = f'●{dirty}' if dirty else '✓'
            dirty_sort = dirty
        else:
            dirty = g.get('file_count', 0)
            dirty_disp = f'{dirty} files'
            dirty_sort = dirty
        if not is_repo:
            remote = '—'; remote_sort = 0
        elif not g.get('has_remote'):
            remote = 'local'; remote_sort = 1
        elif g.get('visibility') == 'public':
            remote = '🌐 public'; remote_sort = 3
        elif g.get('visibility') == 'private':
            remote = '🔒 private'; remote_sort = 2
        else:
            remote = 'remote'; remote_sort = 2

        run_cell = (
            '<div class="tbl-acts">'
            + _disabled_tbl_btn('clone-btn', '⬇', 'Already cloned locally', 'clone')
            + _disabled_tbl_btn('gen-btn', '✨', 'Already cloned locally', 'setup')
        )
        if p.get('runnable'):
            run_cell += (
                f'<button type="button" class="action-btn run-btn tbl-run" data-act="run" onclick="launchApp(\'{escaped_path}\', event)" '
                f'title="Run server">▶</button>'
            )
        else:
            run_cell += _disabled_tbl_btn('run-btn', '▶', 'No runnable dev server detected', 'run')
        demo_url = project_demo_url(p)
        if demo_url:
            run_cell += (
                f'<a class="action-btn live-btn tbl-run" data-act="live" href="{html.escape(demo_url, quote=True)}" '
                f'target="_blank" rel="noopener" onclick="event.stopPropagation()" '
                f'title="Open live site: {html.escape(demo_url, quote=True)}">🌐</a>'
            )
        else:
            run_cell += _disabled_tbl_btn('live-btn', '🌐', 'No live demo URL configured', 'live')
        gh_url = project_github_url(p)
        if gh_url:
            run_cell += (
                f'<a class="action-btn both-btn tbl-run" data-act="github" href="{html.escape(gh_url, quote=True)}" '
                f'target="_blank" rel="noopener" onclick="event.stopPropagation()" '
                f'title="Open on GitHub: {html.escape(gh_url, quote=True)}">↗</a>'
            )
        else:
            run_cell += _disabled_tbl_btn('both-btn', '↗', 'No GitHub remote configured', 'github')
        has_cat = p.get('has_catalogue')
        has_shot = bool(p.get('screenshot_path'))
        manage_cell = (
            f'<button type="button" class="action-btn manage-inline tbl-run" data-act="manage" onclick="openManage(\'{escaped_path}\', event)" '
            f'title="Manage">⚙</button>'
        )
        if not has_cat:
            manage_cell += (
                f'<button type="button" class="action-btn gen-btn tbl-run" data-act="catalogue" onclick="autogenCatalogue(\'{escaped_path}\', event)" '
                f'title="Create catalogue.json">📋</button>'
            )
        else:
            manage_cell += _disabled_tbl_btn('gen-btn', '📋', 'catalogue.json already present', 'catalogue')
        if has_shot:
            manage_cell += _disabled_tbl_btn('gen-btn', '📸', 'screenshot.png already present', 'screenshot')
        elif p.get('runnable'):
            manage_cell += (
                f'<button type="button" class="action-btn gen-btn tbl-run" data-act="screenshot" onclick="autogenScreenshot(\'{escaped_path}\', event)" '
                f'title="Capture screenshot.png">📸</button>'
            )
        else:
            escaped_title = html.escape(p.get('title') or '', quote=True).replace("'", "\\'")
            escaped_desc = html.escape((p.get('description') or '').replace('\n', ' ').strip(), quote=True).replace("'", "\\'")
            manage_cell += (
                f'<button type="button" class="action-btn gen-btn tbl-run" data-act="screenshot" '
                f'onclick="promptImageGenerator(\'{escaped_path}\', \'{escaped_title}\', \'{escaped_desc}\', event)" '
                f'title="No dev server — generate image prompt">🎨</button>'
            )
        git = p.get('git') or {}
        if git.get('is_repo') and git.get('uncommitted'):
            manage_cell += (
                f'<button type="button" class="action-btn sync-btn tbl-run" data-act="commit" onclick="commitNow(\'{escaped_path}\', event)" '
                f'title="Commit and push">⬆</button>'
            )
        else:
            commit_tip = "No uncommitted changes" if git.get('is_repo') else "Not a git repository"
            manage_cell += _disabled_tbl_btn('sync-btn', '⬆', commit_tip, 'commit')
        if not git.get('has_remote'):
            manage_cell += (
                f'<button type="button" class="action-btn pub-btn tbl-run" data-act="publish" onclick="publishNow(\'{escaped_path}\', event)" '
                f'title="Publish to GitHub">🐙</button>'
            )
        else:
            manage_cell += _disabled_tbl_btn('pub-btn', '🐙', 'Already on GitHub', 'publish')
        manage_cell += '</div>'
        cat_cell = ('<span class="has-yes" title="catalogue.json present">✓</span>'
                    if has_cat else
                    f'<button class="mini-gen" onclick="autogenCatalogue(\'{escaped_path}\', event)" title="Create catalogue.json">＋</button>')
        escaped_title_shot = html.escape(p.get('title') or '', quote=True).replace("'", "\\'")
        escaped_desc_shot = html.escape((p.get('description') or '').replace('\n', ' ').strip(), quote=True).replace("'", "\\'")
        shot_cell = ('<span class="has-yes" title="screenshot.png present">✓</span>'
                     if has_shot else
                     (f'<button class="mini-gen" onclick="autogenScreenshot(\'{escaped_path}\', event)" title="Capture screenshot.png">📸</button>'
                      if p.get('runnable') else
                      f'<button class="mini-gen" onclick="promptImageGenerator(\'{escaped_path}\', \'{escaped_title_shot}\', \'{escaped_desc_shot}\', event)" title="No dev server — generate image prompt">🎨</button>'))
        port = p.get('server_port')
        if port:
            pcls = 'port-pill ' + ('conflict' if p.get('port_conflict') else ('designated' if p.get('port_designated') else 'auto'))
            warn = '⚠ ' if p.get('port_conflict') else ''
            port_cell = f'<span class="{pcls}" data-port="{port}">{warn}:{port}</span>'
            port_sort = port
        else:
            port_cell = '—'
            port_sort = 0
        group = p.get("sorter_group") or ""
        search_str = html.escape(
            f"{p['title']} {p.get('rel_path','')} {cat} {status} {branch} {group}", quote=True
        )
        branch_title = (
            f' title="{html.escape(g.get("current_branch") or "", quote=True)}"'
            if is_repo and g.get('current_branch') else ''
        )
        rows += f'''<tr class="table-row searchable" {item_filter_attrs(p)} data-search="{search_str}" data-port="{port or ''}" onclick="openProject('{escaped_path}', event)">
            <td class="td-title col-project" title="{title}">{title}</td>
            <td class="col-category"><span class="chip chip-{cat.lower()}">{html.escape(cat)}</span></td>
            <td class="col-group" data-sort="{html.escape(group.lower())}" onclick="event.stopPropagation()">{group_select_html(p, columns)}</td>
            <td class="td-branch col-branch" data-sort="{html.escape((g.get('current_branch') or '').lower())}"{branch_title}>{branch}</td>
            <td data-sort="{sync_sort}" class="td-mono col-sync">{sync}</td>
            <td data-sort="{dirty_sort}" class="td-mono col-dirty">{dirty_disp}</td>
            <td class="col-remote" data-sort="{remote_sort}">{remote}</td>
            <td class="col-commit" data-sort="{commit_ts}">{commit_rel}</td>
            <td class="col-modified" data-sort="{mtime}">{mod}</td>
            <td class="col-status">{status}</td>
            <td data-sort="{port_sort}" class="td-port col-port">{port_cell}</td>
            <td data-sort="{1 if has_cat else 0}" class="td-has col-cat">{cat_cell}</td>
            <td data-sort="{1 if has_shot else 0}" class="td-has col-shot">{shot_cell}</td>
            <td class="td-run col-actions" data-sort="{1 if p.get('runnable') else 0}">{run_cell}{manage_cell}</td>
        </tr>'''

    col_toggles = [
        ('category', 'Category'),
        ('group', 'Group'),
        ('branch', 'Branch'),
        ('sync', 'Sync'),
        ('dirty', 'Dirty'),
        ('remote', 'Remote'),
        ('commit', 'Last commit'),
        ('modified', 'Modified'),
        ('status', 'Status'),
        ('port', 'Port'),
        ('cat', 'Cat'),
        ('shot', 'Shot'),
    ]
    col_chips = ''.join(
        f'<button type="button" class="fchip col-chip" data-col="{key}" '
        f'aria-pressed="true" onclick="toggleTableCol(\'{key}\')">{label}</button>'
        for key, label in col_toggles
    )

    act_toggles = [
        ('clone', '⬇', 'Clone', 'Clone an uncloned GitHub repo into ~/<name> and open it in your editor'),
        ('setup', '✨', 'Setup', 'Clone repo, then auto-generate catalogue.json and screenshot.png locally'),
        ('run', '▶', 'Run', 'Start the project dev server and open it in Chrome'),
        ('live', '🌐', 'Live', 'Open the live demo or GitHub Pages site in a new tab'),
        ('github', '↗', 'GitHub', 'Open the repository page on GitHub'),
        ('manage', '⚙', 'Manage', 'Open Manage modal (catalogue, screenshot, publish, README)'),
        ('catalogue', '📋', 'Catalogue', 'Auto-generate catalogue.json metadata file for this project'),
        ('screenshot', '📸', 'Screenshot', 'Start the project server and capture screenshot.png'),
        ('commit', '⬆', 'Commit', 'Stage, commit, and push uncommitted git changes'),
        ('publish', '🐙', 'Publish', 'Create or update the GitHub repo (Pages optional)'),
    ]
    if PUBLIC_MODE:
        act_bar_html = ''
        act_guide_html = ''
    else:
        act_chips = ''.join(
            f'<button type="button" class="fchip col-chip act-chip" data-act-toggle="{key}" '
            f'aria-pressed="true" title="{html.escape(desc, quote=True)}" '
            f'onclick="toggleTableAct(\'{key}\')">{icon} {label}</button>'
            for key, icon, label, desc in act_toggles
        )
        act_guide_rows = ''.join(
            f'<tr onclick="toggleTableAct(\'{key}\')">'
            f'<td class="ag-icon">{icon}</td>'
            f'<td class="ag-name">{label}</td>'
            f'<td class="ag-desc">{html.escape(desc)}</td>'
            f'<td class="ag-state"><input type="checkbox" data-act-cb="{key}" checked '
            f'onclick="event.stopPropagation(); toggleTableAct(\'{key}\')" aria-label="Show {label} button"></td>'
            f'</tr>'
            for key, icon, label, desc in act_toggles
        )
        act_bar_html = f'''
        <div class="table-bar-group table-act-group" id="tableActBar" role="group" aria-label="Toggle action buttons">
            <span class="table-col-label">Buttons</span>
            <div class="table-col-chips">{act_chips}</div>
            <div class="table-col-presets">
                <button type="button" class="fchip col-preset" onclick="setTableActPreset('all')" title="Show all 10 action buttons">All</button>
                <button type="button" class="fchip col-preset" id="actGuideBtn" aria-expanded="false" onclick="toggleActGuide()" title="Show or hide icon guide explaining each button">? Key</button>
            </div>
        </div>'''
        act_guide_html = f'''
    <div class="act-guide" id="actGuide" style="display:none">
        <table class="act-guide-table">
            <thead><tr><th>Icon</th><th>Button</th><th>What it does</th><th>Show</th></tr></thead>
            <tbody>{act_guide_rows}</tbody>
        </table>
    </div>'''

    return f'''
    <div class="table-col-bar" id="tableColBar" role="group" aria-label="Toggle table columns and buttons">
        <div class="table-bar-group">
            <span class="table-col-label">Columns</span>
            <div class="table-col-chips">{col_chips}</div>
            <div class="table-col-presets">
                <button type="button" class="fchip col-preset" onclick="setTableColPreset('compact')" title="Show only key columns (Project, Dirty, Remote, Port, Actions)">Compact</button>
                <button type="button" class="fchip col-preset" onclick="setTableColPreset('all')" title="Show all columns">All</button>
            </div>
        </div>{act_bar_html}
    </div>{act_guide_html}
    <div class="table-container">
        <table class="data-table" id="dataTable">
            <thead><tr>
                <th class="sortable-th col-project" onclick="sortTable(0,'text')">Project</th>
                <th class="sortable-th col-category" onclick="sortTable(1,'text')">Category</th>
                <th class="sortable-th col-group" onclick="sortTable(2,'text')">Group</th>
                <th class="sortable-th col-branch" onclick="sortTable(3,'text')">Branch</th>
                <th class="sortable-th col-sync" onclick="sortTable(4,'num')">Sync</th>
                <th class="sortable-th col-dirty" onclick="sortTable(5,'num')">Dirty</th>
                <th class="sortable-th col-remote" onclick="sortTable(6,'num')">Remote</th>
                <th class="sortable-th col-commit" onclick="sortTable(7,'num')">Last commit</th>
                <th class="sortable-th col-modified" onclick="sortTable(8,'num')">Modified</th>
                <th class="sortable-th col-status" onclick="sortTable(9,'text')">Status</th>
                <th class="sortable-th col-port" onclick="sortTable(10,'num')">Port</th>
                <th class="sortable-th col-cat" onclick="sortTable(11,'num')" title="catalogue.json present?">Cat</th>
                <th class="sortable-th col-shot" onclick="sortTable(12,'num')" title="screenshot.png present?">Shot</th>
                <th class="sortable-th col-actions" onclick="sortTable(13,'num')">Actions</th>
            </tr></thead>
            <tbody>{rows}</tbody>
        </table>
    </div>
    '''


def generate_html(projects: List[Dict]) -> str:
    """Generate HTML dashboard."""

    group_data = load_repo_groups()

    if PUBLIC_MODE:
        try:
            display_projects = github_repos.load_public_projects(
                progress=lambda m: print(f"   {m}", flush=True))
        except Exception as e:
            print(f"⚠️  Public GitHub repos unavailable: {e}")
            display_projects = []
        allowed = set()
        for p in display_projects:
            p.setdefault('source', 'github')
            anonymize_project_for_public(p)
            allowed.update(_project_name_keys(p))
        allowed.update(public_repo_names())
        group_data = sanitize_groups_for_public(group_data, allowed)
        for p in display_projects:
            assign_sorter_group(p, group_data["by_repo"])
    else:
        # Common macOS system folders are noise in a single list; hide them.
        display_projects = [p for p in projects if not p.get('is_common_osx')]
        for p in display_projects:
            p.setdefault('source', 'local')

        # Append remote-only GitHub repos (not cloned locally). Deduped by the
        # owner/repo of each local clone's origin remote.
        local_remotes = set()
        for p in display_projects:
            g = p.get('git') or {}
            if g.get('owner') and g.get('repo_name'):
                local_remotes.add(f"{g['owner']}/{g['repo_name']}")
        try:
            remote_projects = github_repos.load_remote_projects(local_remotes)
        except Exception as e:
            print(f"⚠️  GitHub repos unavailable: {e}")
            remote_projects = []
        display_projects = display_projects + remote_projects

        for p in display_projects:
            assign_sorter_group(p, group_data["by_repo"])

        # Port registry: detect collisions (same port designated by >1 project) and
        # write a ports.json the server uses for the live Ports overview.
        port_owners: Dict[int, List[Dict]] = {}
        for p in display_projects:
            port = p.get('server_port')
            if port:
                port_owners.setdefault(port, []).append(p)
        for p in display_projects:
            port = p.get('server_port')
            p['port_conflict'] = bool(port and len(port_owners.get(port, [])) > 1)
        try:
            registry = {
                'generated': datetime.now().isoformat(),
                'projects': [
                    {
                        'title': p['title'],
                        'path': p['path'],
                        'port': p.get('server_port'),
                        'designated': p.get('port_designated', False),
                        'type': p.get('server_type'),
                    }
                    for p in display_projects if p.get('server_port')
                ],
            }
            (Path(__file__).parent / 'ports.json').write_text(json.dumps(registry, indent=2))
        except Exception:
            pass

    pinned_projects = [p for p in display_projects if p['is_pinned']]

    # Default ordering for the single grid: most recent activity first,
    # pinned projects floated to the top. Client-side JS re-sorts on demand.
    def recency(p):
        return max(p.get('last_commit_ts') or 0, p.get('mtime') or 0)
    grid_ordered = sorted(
        display_projects,
        key=lambda p: (p.get('is_pinned', False), recency(p)),
        reverse=True,
    )
    grid_cards_html = ''.join(generate_card_html(p, show_category=True) for p in grid_ordered)

    # Category filter chips (only categories that actually have projects)
    cat_emoji = {"RESEARCH": "🔬", "TEACHING": "📚", "TOOLS": "🛠️",
                 "PUZZLES": "🧩", "HARDWARE": "🔧", "OTHER": "📂", "HOME": "🏠",
                 "AGENTS": "🤖", "GITHUB": "☁"}
    cat_label_override = {"GITHUB": "GitHub", "AGENTS": "Agents"}
    present_categories = []
    for cat in MAIN_CATEGORIES + ["OTHER", "HOME", "AGENTS", "GITHUB"]:
        count = sum(1 for p in display_projects if p['category'] == cat)
        if count:
            present_categories.append((cat, count))

    n_local = sum(1 for p in display_projects if p.get('source') != 'github' and not p.get('is_stale'))
    n_github = sum(1 for p in display_projects if p.get('source') == 'github')
    agent_count = sum(1 for p in display_projects if p['category'] == 'AGENTS' and not p.get('is_stale'))
    stale_agent_count = sum(1 for p in display_projects if p.get('is_stale'))

    filter_chips = ['<button class="fchip active" data-filter="all" onclick="setFilter(this,\'all\')">All</button>']
    if not PUBLIC_MODE:
        filter_chips.append(
            f'<button class="fchip" data-filter="__local" onclick="setFilter(this,\'__local\')">💻 Local <span class="fchip-count">{n_local}</span></button>'
        )
        if pinned_projects:
            filter_chips.append(
                f'<button class="fchip" data-filter="__pinned" onclick="setFilter(this,\'__pinned\')">📌 Pinned</button>'
            )
        for cat, count in present_categories:
            emoji = cat_emoji.get(cat, '📁')
            label = cat_label_override.get(cat, cat.title())
            if cat == 'AGENTS':
                active_cnt = sum(1 for p in display_projects if p['category'] == 'AGENTS' and not p.get('is_stale'))
                count_str = f'{active_cnt}' if active_cnt == count else f'{active_cnt}/{count}'
            else:
                count_str = str(count)
            filter_chips.append(
                f'<button class="fchip" data-filter="{cat}" onclick="setFilter(this,\'{cat}\')">'
                f'{emoji} {label} <span class="fchip-count">{count_str}</span></button>'
            )
        if agent_count:
            filter_chips.append(
                f'<label class="fchip stale-toggle agents-toggle active" title="Show or hide agent worktree/scratch repos">'
                f'<input type="checkbox" id="showAgents" checked onchange="toggleAgents(this.checked)">'
                f' 🤖 Show agents <span class="fchip-count">{agent_count}</span></label>'
            )
        if stale_agent_count:
            filter_chips.append(
                f'<label class="fchip stale-toggle" title="Show stale agent worktree groups (&gt;{AGENT_STALE_DAYS}d old with no uncommitted edits)">'
                f'<input type="checkbox" id="showStaleAgents" onchange="toggleStaleAgents(this.checked)">'
                f' ⏳ Stale <span class="fchip-count">{stale_agent_count}</span></label>'
            )
    filter_chips_html = ''.join(filter_chips)

    if not PUBLIC_MODE:
        n_pub = sum(1 for p in display_projects
                    if not p.get('is_stale') and ((p.get('git') or {}).get('visibility') == 'public'))
        n_priv = sum(1 for p in display_projects
                     if not p.get('is_stale') and ((p.get('git') or {}).get('visibility') != 'public'))
        vis_filters_block = (
            '<div class="filter-row">'
            '<span class="filter-row-label">Visibility</span>'
            '<div class="filter-chips vis-chips" id="visFilterChips">'
            '<button class="fchip active" data-vis="all" onclick="setVisFilter(this,\'all\')">Both</button>'
            f'<button class="fchip" data-vis="public" onclick="setVisFilter(this,\'public\')" title="Public GitHub repos">🌐 Public <span class="fchip-count">{n_pub}</span></button>'
            f'<button class="fchip" data-vis="private" onclick="setVisFilter(this,\'private\')" title="Private GitHub repos and local-only folders">🔒 Private <span class="fchip-count">{n_priv}</span></button>'
            '</div>'
            '</div>'
        )
    else:
        vis_filters_block = ''

    group_chip_bits = []
    for col in group_data.get("columns") or []:
        cid = str(col.get("id") or "")
        title = (col.get("title") or "Untitled").strip() or "Untitled"
        count = sum(1 for p in display_projects if p.get("sorter_group_id") == cid)
        if not cid or count == 0:
            continue
        group_chip_bits.append(
            f'<button class="fchip" data-group="{html.escape(cid, quote=True)}" '
            f'onclick="setGroupFilter(this,\'{_js_str(cid)}\')">'
            f'{html.escape(title)} <span class="fchip-count">{count}</span></button>'
        )
    if group_chip_bits:
        group_chips_html = (
            '<button class="fchip active" data-group="all" onclick="setGroupFilter(this,\'all\')">All groups</button>'
            + ''.join(group_chip_bits)
        )
        group_filters_block = (
            '<div class="filter-row">'
            '<span class="filter-row-label">Groups</span>'
            f'<div class="filter-chips group-chips">{group_chips_html}</div>'
            + ('' if PUBLIC_MODE else
               '<a class="rows-hint" href="sorter.html" style="margin:6px 0 0;white-space:nowrap">Edit categories</a>')
            + '</div>'
        )
    else:
        group_filters_block = ''

    # Stats
    total = len(display_projects)
    with_catalogue = len([p for p in display_projects if p['has_catalogue']])

    # Feed + Table + sorter-category rows
    feed_html = generate_feed_html(display_projects)
    table_html = generate_table_html(display_projects, group_data.get("columns") or [])
    group_rows_html = generate_group_rows_html(display_projects, group_data)
    groups_json = json.dumps({
        "colsPerRow": group_data.get("colsPerRow") or "auto",
        "columns": group_data.get("columns") or [],
    }, ensure_ascii=False)
    has_group_rows = "true" if group_rows_html else "false"
    rows_view_btn = (
        '<button class="view-btn" data-view="rows" onclick="switchView(\'rows\')">☰ Rows</button>'
        if group_rows_html else ""
    )
    rows_view_block = (
        f'<div id="view-rows" class="view" style="display:none">'
        f'<p class="rows-hint">Rows are the categories from the repo sorter.'
        + ('' if PUBLIC_MODE else ' Drag ⋮⋮ to reorder. <a href="sorter.html">Edit categories</a>')
        + '</p>'
        f'{group_rows_html}</div>'
        if group_rows_html else ""
    )

    if PUBLIC_MODE:
        page_title = "kyProjects — Kyle Mathewson"
        page_description = (
            '<meta name="description" content="kyProjects — Public GitHub projects by Kyle Mathewson.">\n'
            '    <link rel="canonical" href="https://kylemath.github.io/kyProjects/">'
        )
        header_heading = "kyProjects"
        header_right = f'''<div class="stats">
                            <div class="stat">{total} public repos</div>
                            <div class="stat">{with_catalogue} catalogued</div>
                        </div>'''
        extra_controls = '''<a class="port-overview-btn" href="https://github.com/kylemath">GitHub</a>
                    <a class="port-overview-btn" href="https://kylemathewson.com">Homepage</a>
                    <button class="legend-btn" onclick="toggleLegend()" title="Show key for icons and colors">? Legend</button>'''
        public_page_js = "true"
    else:
        page_title = "kyProjects"
        page_description = ""
        header_heading = "kyProjects"
        header_right = f'''<div class="stats">
                            <div class="stat">{total} projects</div>
                            <div class="stat">{with_catalogue} catalogued</div>
                            <div class="stat">{len(pinned_projects)} pinned</div>
                            <div class="stat" id="serverStatus">⏳</div>
                        </div>
                        <button class="shutdown-btn" onclick="shutdownDashboard()" title="Stop the kyProjects server">⏹ Stop server</button>'''
        extra_controls = '''<div class="editor-switcher" id="editorSwitcher" title="Default IDE for project clicks">
                        <button class="editor-btn" data-editor="antigravity" onclick="setEditor('antigravity')">⚡ Antigravity</button>
                        <button class="editor-btn" data-editor="cursor" onclick="setEditor('cursor')">Cursor</button>
                    </div>
                    <button class="port-overview-btn" id="portsBtn" onclick="openPorts()" title="All designated ports + conflicts">🔌 Ports</button>
                    <button class="port-overview-btn newproj-btn" id="newProjBtn" onclick="newProject()" title="Create a new folder in ~ and open it in Antigravity IDE">＋ New project</button>
                    <button class="port-overview-btn" id="refreshBtn" onclick="reloadWithFreshCards()" title="Rescan local folders and git status, then reload">↻ Refresh</button>
                    <button class="port-overview-btn" id="ghRefreshBtn" onclick="refreshGithub()" title="Re-fetch your GitHub repos (incl. private)">↻ GitHub</button>
                    <button class="legend-btn" onclick="toggleLegend()" title="Show key for icons and colors">? Legend</button>'''
        public_page_js = "false"

    theme_switcher_html = '''<div class="theme-switcher" id="themeSwitcher" role="group" aria-label="Color theme">
                            <button class="theme-btn" data-theme-pref="auto" onclick="setTheme('auto')" title="Follow system light/dark appearance">Auto</button>
                            <button class="theme-btn" data-theme-pref="light" onclick="setTheme('light')" title="Light mode">☀</button>
                            <button class="theme-btn" data-theme-pref="dark" onclick="setTheme('dark')" title="Dark mode">🌙</button>
                        </div>'''

    # Full HTML
    page = f'''<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <meta name="color-scheme" content="light dark">
    <title>{page_title}</title>
    {page_description}
    <meta name="theme-color" content="#0a0a0b">
    <link rel="icon" type="image/png" sizes="32x32" href="favicon-32.png">
    <link rel="apple-touch-icon" href="apple-touch-icon.png">
    <link rel="manifest" href="manifest.webmanifest">
    <script>
        (function() {{
            let pref = 'auto';
            try {{
                const saved = localStorage.getItem('dashboardTheme');
                if (saved === 'light' || saved === 'dark' || saved === 'auto') pref = saved;
            }} catch (e) {{}}
            const sysLight = window.matchMedia && window.matchMedia('(prefers-color-scheme: light)').matches;
            const resolved = pref === 'auto' ? (sysLight ? 'light' : 'dark') : pref;
            document.documentElement.setAttribute('data-theme', resolved);
            document.documentElement.setAttribute('data-theme-pref', pref);
            const meta = document.querySelector('meta[name="theme-color"]');
            if (meta) meta.setAttribute('content', resolved === 'light' ? '#ffffff' : '#0a0a0b');
        }})();
    </script>
    <style>
        * {{ margin: 0; padding: 0; box-sizing: border-box; }}
        
        body {{
            font-family: -apple-system, BlinkMacSystemFont, 'Inter', 'Segoe UI', Roboto, sans-serif;
            background: #0a0a0b;
            min-height: 100vh;
            color: #f5f5f6;
        }}
        
        .main-layout {{
            min-height: 100vh;
        }}
        
        .main-content {{ padding: 20px 40px; }}
        
        header {{ text-align: center; margin-bottom: 25px; }}
        
        header h1 {{
            font-size: 32px;
            margin-bottom: 6px;
            background: linear-gradient(135deg, #667eea 0%, #764ba2 100%);
            -webkit-background-clip: text;
            -webkit-text-fill-color: transparent;
            background-clip: text;
        }}
        
        header p {{ font-size: 13px; opacity: 0.7; }}
        
        .stats {{
            display: flex;
            gap: 12px;
            justify-content: center;
            margin-top: 12px;
            flex-wrap: wrap;
        }}
        
        .stat {{
            background: rgba(255,255,255,0.1);
            padding: 6px 14px;
            border-radius: 15px;
            font-size: 12px;
        }}
        
        .search-box {{ max-width: 500px; margin: 0 auto 25px; }}
        
        .search-box input {{
            width: 100%;
            padding: 10px 18px;
            font-size: 14px;
            border: none;
            border-radius: 20px;
            background: rgba(255,255,255,0.1);
            color: white;
            outline: none;
        }}
        
        .search-box input::placeholder {{ color: rgba(255,255,255,0.4); }}
        .search-box input:focus {{ background: rgba(255,255,255,0.15); box-shadow: 0 0 0 2px rgba(102,126,234,0.5); }}
        
        /* Category rows layout (Netflix-style) */
        .categories-container {{
            display: flex;
            flex-direction: column;
            gap: 25px;
        }}
        
        .category-row {{
            padding: 0;
        }}
        
        .category-row.row-even {{
            background: rgba(255,255,255,0.02);
            margin: 0 -40px;
            padding: 15px 40px;
        }}
        
        .category-row.row-odd {{
            background: rgba(0,0,0,0.1);
            margin: 0 -40px;
            padding: 15px 40px;
        }}
        
        .category-row.row-pinned,
        .category-row.row-recent {{
            margin: 0 -40px;
            padding: 15px 40px;
        }}
        
        .row-header {{
            display: flex;
            align-items: center;
            gap: 12px;
            margin-bottom: 12px;
        }}
        
        .row-header h2 {{
            font-size: 18px;
            color: #fff;
            margin: 0;
            padding: 6px 14px;
            border-radius: 6px;
        }}
        
        .row-header .count {{
            background: rgba(255,255,255,0.15);
            padding: 4px 12px;
            border-radius: 12px;
            font-size: 12px;
            color: rgba(255,255,255,0.8);
        }}

        .row-handle {{
            flex-shrink: 0;
            cursor: grab;
            color: rgba(255,255,255,0.35);
            font-size: 14px;
            line-height: 1;
            letter-spacing: -1px;
            padding: 4px 2px;
            user-select: none;
        }}
        .row-handle:hover {{ color: rgba(255,255,255,0.8); }}
        .row-handle:active {{ cursor: grabbing; }}
        .category-row.row-dragging {{ opacity: 0.35; }}
        .row-placeholder {{
            height: 8px;
            border-radius: 4px;
            background: #667eea;
            box-shadow: 0 0 10px rgba(102,126,234,0.6);
            margin: 2px 0 10px;
        }}
        .rows-hint {{
            font-size: 12.5px;
            opacity: 0.6;
            margin: 0 0 16px;
        }}
        .rows-hint a {{ color: #a5b4fc; }}
        
        /* Category colors */
        .cat-pinned {{ background: linear-gradient(135deg, #f6e05e 0%, #d69e2e 100%); color: #744210; }}
        .cat-recent {{ background: linear-gradient(135deg, #4fd1c5 0%, #319795 100%); }}
        .cat-research {{ background: linear-gradient(135deg, #667eea 0%, #5a67d8 100%); }}
        .cat-teaching {{ background: linear-gradient(135deg, #48bb78 0%, #38a169 100%); }}
        .cat-tools {{ background: linear-gradient(135deg, #ed8936 0%, #dd6b20 100%); }}
        .cat-puzzles {{ background: linear-gradient(135deg, #9f7aea 0%, #805ad5 100%); }}
        .cat-hardware {{ background: linear-gradient(135deg, #e53e3e 0%, #c53030 100%); }}
        .cat-other {{ background: linear-gradient(135deg, #718096 0%, #4a5568 100%); }}
        .cat-home {{ background: linear-gradient(135deg, #38b2ac 0%, #2c7a7b 100%); }}
        
        .row-pinned {{ background: rgba(246,224,94,0.08) !important; }}
        .row-recent {{ background: rgba(79,209,197,0.08) !important; }}
        .row-home {{ background: rgba(56,178,172,0.06) !important; margin: 0 -40px; padding: 15px 40px; }}
        
        .row-content {{
            display: flex;
            gap: 15px;
            overflow-x: auto;
            padding-bottom: 10px;
            scroll-snap-type: x mandatory;
        }}
        
        .row-content::-webkit-scrollbar {{
            height: 6px;
        }}
        
        .row-content::-webkit-scrollbar-track {{
            background: rgba(255,255,255,0.05);
            border-radius: 3px;
        }}
        
        .row-content::-webkit-scrollbar-thumb {{
            background: rgba(255,255,255,0.2);
            border-radius: 3px;
        }}
        
        .row-content::-webkit-scrollbar-thumb:hover {{
            background: rgba(255,255,255,0.3);
        }}
        
        .project-card {{
            background: rgba(255,255,255,0.08);
            border-radius: 10px;
            overflow: hidden;
            transition: all 0.2s ease;
            display: flex;
            flex-direction: column;
            cursor: pointer;
            position: relative;
            border: 1px solid rgba(255,255,255,0.08);
            flex-shrink: 0;
            width: 180px;
            scroll-snap-align: start;
        }}
        
        .project-card:hover {{
            transform: scale(1.05);
            background: rgba(255,255,255,0.12);
            border-color: rgba(102,126,234,0.4);
            z-index: 10;
        }}
        
        .project-card.pinned {{ border-color: rgba(255,193,7,0.4); }}
        
        .project-card.compact {{
            flex-direction: row;
            height: 65px;
        }}
        
        .project-card.compact .screenshot-container {{
            width: 85px;
            height: 65px;
            flex-shrink: 0;
        }}
        
        .project-card.compact .project-info {{
            padding: 6px 10px;
            justify-content: center;
        }}
        
        .project-card.compact .project-info h3 {{
            font-size: 12px;
            margin-bottom: 2px;
        }}
        
        .project-card.compact .one-liner {{
            font-size: 10px;
            -webkit-line-clamp: 2;
        }}
        
        .project-card.compact .pin-btn {{
            padding: 3px;
            font-size: 11px;
            width: 22px;
            height: 22px;
        }}
        
        .screenshot-container {{
            width: 100%;
            height: 220px;
            background: rgba(0,0,0,0.3);
            display: flex;
            align-items: center;
            justify-content: center;
            overflow: hidden;
            position: relative;
        }}
        
        .screenshot {{ width: 100%; height: 100%; object-fit: cover; }}
        .no-screenshot {{ font-size: 40px; opacity: 0.3; }}
        
        .badges {{
            position: absolute;
            top: 4px;
            left: 4px;
            display: flex;
            gap: 3px;
        }}
        
        .badge {{
            background: rgba(0,0,0,0.6);
            padding: 2px 6px;
            border-radius: 4px;
            font-size: 9px;
            font-weight: 500;
        }}
        
        /* Category badge colors matching headers */
        .badge.cat-pinned {{ background: rgba(214,158,46,0.9); color: #744210; }}
        .badge.cat-recent {{ background: rgba(49,151,149,0.9); }}
        .badge.cat-research {{ background: rgba(102,126,234,0.85); }}
        .badge.cat-teaching {{ background: rgba(72,187,120,0.85); }}
        .badge.cat-tools {{ background: rgba(237,137,54,0.85); }}
        .badge.cat-puzzles {{ background: rgba(159,122,234,0.85); }}
        .badge.cat-hardware {{ background: rgba(229,62,62,0.85); }}
        .badge.cat-other {{ background: rgba(113,128,150,0.85); }}
        .badge.cat-home {{ background: rgba(56,178,172,0.85); }}
        .badge.server {{ background: rgba(76,175,80,0.9); color: #fff; font-weight: 700; }}
        
        /* Run / Open-both action buttons (bottom of screenshot, reveal on hover) */
        .card-actions {{
            position: absolute;
            bottom: 6px;
            left: 6px;
            right: 6px;
            display: flex;
            gap: 6px;
            opacity: 0;
            transform: translateY(6px);
            transition: opacity 0.2s, transform 0.2s;
        }}
        
        .project-card:hover .card-actions {{ opacity: 1; transform: translateY(0); }}
        
        .action-btn {{
            border: none;
            border-radius: 6px;
            padding: 5px 8px;
            font-size: 12px;
            font-weight: 600;
            cursor: pointer;
            color: #fff;
            backdrop-filter: blur(4px);
            display: flex;
            align-items: center;
            justify-content: center;
        }}
        
        .action-btn.run-btn {{ background: rgba(76,175,80,0.92); flex: 1; }}
        .action-btn.run-btn:hover {{ background: rgba(76,175,80,1); }}
        .action-btn.both-btn {{ background: rgba(102,126,234,0.92); }}
        .action-btn.both-btn:hover {{ background: rgba(102,126,234,1); }}
        .action-btn:active {{ transform: scale(0.95); }}
        
        .project-info {{
            padding: 10px;
            flex-grow: 1;
            display: flex;
            flex-direction: column;
        }}
        
        .project-info h3 {{
            font-size: 13px;
            margin-bottom: 4px;
            color: #fff;
            line-height: 1.2;
            display: -webkit-box;
            -webkit-line-clamp: 2;
            -webkit-box-orient: vertical;
            overflow: hidden;
        }}
        
        .one-liner {{
            font-size: 11px;
            color: rgba(255,255,255,0.5);
            margin-bottom: 0;
            flex-grow: 1;
            line-height: 1.3;
            display: -webkit-box;
            -webkit-line-clamp: 2;
            -webkit-box-orient: vertical;
            overflow: hidden;
        }}
        
        .project-path {{
            display: none;
        }}
        
        .tags {{ display: none; }}
        
        .pin-btn {{
            position: absolute;
            top: 6px;
            right: 6px;
            background: rgba(0,0,0,0.5);
            border: none;
            border-radius: 50%;
            width: 26px;
            height: 26px;
            cursor: pointer;
            opacity: 0;
            transition: opacity 0.2s, transform 0.2s;
            font-size: 12px;
            display: flex;
            align-items: center;
            justify-content: center;
        }}
        
        .project-card:hover .pin-btn {{ opacity: 1; }}
        .pin-btn:hover {{ transform: scale(1.1); }}
        .pin-btn.pinned {{ opacity: 1; background: rgba(255,193,7,0.3); }}
        
        footer {{
            text-align: center;
            padding: 25px;
            opacity: 0.4;
            font-size: 11px;
        }}
        
        .notification {{
            position: fixed;
            top: 15px;
            right: 15px;
            padding: 10px 16px;
            border-radius: 6px;
            color: white;
            font-size: 13px;
            z-index: 1000;
            animation: slideIn 0.3s ease;
            box-shadow: 0 4px 12px rgba(0,0,0,0.3);
        }}
        
        .notification.success {{ background: #4caf50; }}
        .notification.error {{ background: #f44336; }}
        .notification.info {{ background: #2196f3; }}
        
        /* Home folder osx toggle */
        #homeFoldersContent .project-card[data-osx="true"] {{
            display: none;
        }}
        #homeFoldersContent .project-card[data-osx="true"].visible {{
            display: flex;
        }}

        /* Toggle switch */
        .toggle-label {{
            display: flex;
            align-items: center;
            gap: 8px;
            cursor: pointer;
            margin-left: auto;
            font-size: 12px;
            user-select: none;
        }}
        .toggle-label input {{ display: none; }}
        .toggle-switch {{
            width: 34px;
            height: 18px;
            background: rgba(255,255,255,0.15);
            border-radius: 9px;
            position: relative;
            transition: background 0.2s;
        }}
        .toggle-switch::after {{
            content: '';
            position: absolute;
            top: 2px;
            left: 2px;
            width: 14px;
            height: 14px;
            background: rgba(255,255,255,0.6);
            border-radius: 50%;
            transition: transform 0.2s;
        }}
        .toggle-label input:checked + .toggle-switch {{
            background: rgba(56,178,172,0.6);
        }}
        .toggle-label input:checked + .toggle-switch::after {{
            transform: translateX(16px);
            background: #fff;
        }}
        .toggle-text {{ color: rgba(255,255,255,0.6); }}

        @keyframes slideIn {{
            from {{ transform: translateX(100px); opacity: 0; }}
            to {{ transform: translateX(0); opacity: 1; }}
        }}

        /* ============================================================== */
        /* Modern, high-contrast, neutral theme (overrides + new views)   */
        /* ============================================================== */
        :root {{
            color-scheme: dark;
            --bg:#0a0a0b;
            --bg-grad: radial-gradient(1100px 560px at 72% -12%, #16161b 0%, #0a0a0b 62%);
            --surface:#151518;
            --surface-2:#1c1c20;
            --surface-3:#26262c;
            --card-bg:var(--surface);
            --card-bg-hover:var(--surface-2);
            --card-thumb-bg:var(--surface-3);
            --git-pill-bg:var(--surface-3);
            --border:#2a2a31;
            --border-strong:#3b3b44;
            --text:#f5f5f6;
            --text-dim:#b6b6bf;
            --text-faint:#7c7c87;
            --accent:#6ea8fe;
            --accent-2:#9b8cff;
            --green:#3ecf8e;
            --green-strong:#33bd80;
            --danger:#ef6e6e;
            --on-accent:#0a0a0b;
            --on-fchip:#0a0a0b;
            --overlay-pill-bg:rgba(0,0,0,.68);
            --chip-live-bg:rgba(0,0,0,.35);
            --modal-backdrop:rgba(0,0,0,.6);
            --git-ahead:#7dd3a8;
            --git-behind:#e0a35e;
            --git-dirty:#efb06e;
            --git-pub:#7dd3a8;
            --git-priv:#e6c45e;
            --radius:12px;
            --shadow:0 10px 32px rgba(0,0,0,.5);
            --c-research:#7c9cff; --c-teaching:#5ec98b; --c-tools:#e0a35e;
            --c-puzzles:#b48ef0; --c-hardware:#ef6e6e; --c-other:#9aa0aa;
            --c-home:#5ec9c0; --c-pinned:#e6c45e; --c-recent:#6cc6d6;
            --c-agents:#c084fc;
            --c-github:#b3b9c4;
        }}
        :root[data-theme="light"] {{
            color-scheme: light;
            --bg:#ffffff;
            --bg-grad:none;
            --surface:#f6f6f7;
            --surface-2:#ececef;
            --surface-3:#e2e2e6;
            --card-bg:#f6f6f7;
            --card-bg-hover:#ececef;
            --card-thumb-bg:#e2e2e6;
            --git-pill-bg:#ececef;
            --border:#d5d5db;
            --border-strong:#b7b7c0;
            --text:#000000;
            --text-dim:#1c1c1f;
            --text-faint:#3f3f46;
            --accent:#1d4ed8;
            --accent-2:#6d28d9;
            --green:#16a34a;
            --green-strong:#15803d;
            --danger:#dc2626;
            --on-accent:#ffffff;
            --on-fchip:#ffffff;
            --overlay-pill-bg:rgba(255,255,255,.92);
            --chip-live-bg:rgba(255,255,255,.88);
            --modal-backdrop:rgba(0,0,0,.38);
            --git-ahead:#15803d;
            --git-behind:#b45309;
            --git-dirty:#c2410c;
            --git-pub:#15803d;
            --git-priv:#a16207;
            --shadow:0 10px 28px rgba(0,0,0,.12);
            --c-research:#1d4ed8; --c-teaching:#16a34a; --c-tools:#d97706;
            --c-puzzles:#7c3aed; --c-hardware:#dc2626; --c-other:#52525b;
            --c-home:#0d9488; --c-pinned:#ca8a04; --c-recent:#0891b2;
            --c-agents:#9333ea;
            --c-github:#52525b;
        }}

        body {{
            font-family:-apple-system,BlinkMacSystemFont,'Inter','Segoe UI',Roboto,sans-serif;
            background:var(--bg); background-image:var(--bg-grad);
            background-attachment:fixed; color:var(--text);
            -webkit-font-smoothing:antialiased;
        }}

        .main-content {{ padding:24px clamp(16px,4vw,48px); max-width:1640px; margin:0 auto; }}
        body.view-table .main-content {{ max-width:none; padding:24px clamp(14px,2vw,28px); }}

        header {{ display:flex; flex-direction:column; gap:14px; margin-bottom:22px; text-align:left; }}
        .header-top {{ display:flex; align-items:flex-start; justify-content:space-between; gap:16px; flex-wrap:wrap; }}
        header h1 {{
            font-size:26px; font-weight:700; letter-spacing:-.02em; margin:0 0 4px 0;
            background:none; -webkit-text-fill-color:currentColor; color:var(--text);
            display:flex; align-items:center; gap:10px;
        }}
        header h1 .logo-dot {{ width:22px; height:22px; border-radius:6px;
            object-fit:cover; flex-shrink:0; }}
        .subtitle {{ font-size:12.5px; color:var(--text-faint); }}

        .stats {{ margin-top:0; }}
        .stat {{ background:var(--surface); border:1px solid var(--border); color:var(--text-dim);
            padding:6px 12px; border-radius:999px; font-size:12px; }}

        .controls {{ display:flex; gap:12px; align-items:center; flex-wrap:wrap; }}
        .search-box {{ flex:1; min-width:220px; max-width:none; margin:0; }}
        .search-box input {{
            padding:11px 16px; font-size:14px; border-radius:10px;
            background:var(--surface); border:1px solid var(--border); color:var(--text);
            transition:border-color .15s, box-shadow .15s;
        }}
        .search-box input::placeholder {{ color:var(--text-faint); }}
        .search-box input:focus {{ background:var(--surface); border-color:var(--accent);
            box-shadow:0 0 0 3px rgba(110,168,254,.18); }}

        .view-switcher, .editor-switcher, .theme-switcher {{ display:flex; background:var(--surface); border:1px solid var(--border);
            border-radius:10px; padding:3px; gap:2px; }}
        .view-btn, .editor-btn, .theme-btn {{ border:none; background:transparent; color:var(--text-dim); cursor:pointer;
            padding:7px 13px; border-radius:7px; font-size:13px; font-weight:600;
            display:flex; align-items:center; gap:6px; transition:background .15s,color .15s; white-space:nowrap; }}
        .theme-btn {{ padding:5px 10px; font-size:12px; }}
        .view-btn:hover, .editor-btn:hover, .theme-btn:hover {{ color:var(--text); }}
        .view-btn.active, .theme-btn.active {{ background:var(--surface-3); color:var(--text); }}
        .editor-btn.active {{ background:color-mix(in srgb, var(--accent) 18%, transparent); color:var(--accent); }}

        .view {{ animation:fadeView .2s ease; }}
        @keyframes fadeView {{ from {{ opacity:0; transform:translateY(4px); }} to {{ opacity:1; transform:none; }} }}
        .search-hidden {{ display:none !important; }}

        /* Chips (neutral with a small category-colored dot) */
        .chip {{ display:inline-flex; align-items:center; gap:6px; background:var(--surface-2);
            border:1px solid var(--border); color:var(--text-dim); padding:3px 9px;
            border-radius:999px; font-size:11px; font-weight:600; text-transform:uppercase;
            letter-spacing:.04em; white-space:nowrap; }}
        .chip::before {{ content:''; width:6px; height:6px; border-radius:50%; background:var(--c-other); }}
        .chip-research::before{{background:var(--c-research);}} .chip-teaching::before{{background:var(--c-teaching);}}
        .chip-tools::before{{background:var(--c-tools);}} .chip-puzzles::before{{background:var(--c-puzzles);}}
        .chip-hardware::before{{background:var(--c-hardware);}} .chip-other::before{{background:var(--c-other);}}
        .chip-home::before{{background:var(--c-home);}} .chip-pinned::before{{background:var(--c-pinned);}}
        .chip-recent::before{{background:var(--c-recent);}} .chip-agents::before{{background:var(--c-agents);}} .chip-github::before{{background:var(--c-github);}}
        .chip-group::before{{background:#667eea;}}
        .group-pick {{
            max-width: 160px; background:var(--surface); color:var(--text);
            border:1px solid var(--border); border-radius:8px; padding:4px 6px;
            font-size:12px; cursor:pointer; outline:none;
        }}
        .group-pick:focus {{ border-color:var(--accent); }}
        .cat-github{{--dot:var(--c-github);background:none;color:var(--text);}}
        .badge.cat-github {{ background:var(--overlay-pill-bg); color:var(--text); }}

        /* GitHub (not-cloned) cards */
        .github-card {{ border-style:dashed; border-color:var(--border-strong); }}
        .github-card .screenshot-container {{ background:var(--surface-2); }}
        .github-card:hover {{ border-style:solid; }}
        .git-pill.cloud {{ color:var(--text); background:var(--surface-3); }}
        .action-btn.clone-btn {{ background:var(--accent); color:var(--on-accent); flex:1; }}
        .action-btn.clone-btn:hover {{ filter:brightness(1.08); }}
        .newproj-btn {{ background:var(--accent); color:var(--on-accent); border-color:var(--accent); }}
        .newproj-btn:hover {{ filter:brightness(1.08); color:var(--on-accent); }}
        .gh-tag {{ font-size:10px; color:var(--text-faint); }}
        .github-row td {{ opacity:.92; }}

        /* Grid view neutralization */
        .categories-container {{ gap:22px; }}
        .category-row.row-even, .category-row.row-odd,
        .category-row.row-pinned, .category-row.row-recent, .row-home {{
            margin:0 !important; padding:0 !important; background:transparent !important;
        }}
        .row-header h2 {{ font-size:13px; font-weight:700; text-transform:uppercase;
            letter-spacing:.06em; color:var(--text); padding:0; background:none !important;
            display:flex; align-items:center; gap:8px; }}
        .row-header h2::before {{ content:''; width:8px; height:8px; border-radius:3px;
            background:var(--dot,var(--c-other)); }}
        .cat-pinned{{--dot:var(--c-pinned);background:none;color:var(--text);}}
        .cat-recent{{--dot:var(--c-recent);background:none;color:var(--text);}}
        .cat-research{{--dot:var(--c-research);background:none;color:var(--text);}}
        .cat-teaching{{--dot:var(--c-teaching);background:none;color:var(--text);}}
        .cat-tools{{--dot:var(--c-tools);background:none;color:var(--text);}}
        .cat-puzzles{{--dot:var(--c-puzzles);background:none;color:var(--text);}}
        .cat-hardware{{--dot:var(--c-hardware);background:none;color:var(--text);}}
        .cat-other{{--dot:var(--c-other);background:none;color:var(--text);}}
        .cat-home{{--dot:var(--c-home);background:none;color:var(--text);}}
        .cat-agents{{--dot:var(--c-agents);background:none;color:var(--text);}}
        .row-handle {{ color:var(--text-faint); }}
        .row-handle:hover {{ color:var(--text); }}
        .rows-hint {{ color:var(--text-faint); }}
        .rows-hint a {{ color:var(--accent); }}
        .row-header .count {{ background:var(--surface); border:1px solid var(--border);
            color:var(--text-faint); padding:3px 10px; }}

        .row-content {{ gap:14px; }}
        .row-content::-webkit-scrollbar {{ height:8px; }}
        .row-content::-webkit-scrollbar-track {{ background:transparent; }}
        .row-content::-webkit-scrollbar-thumb {{ background:var(--border-strong); border-radius:4px; }}
        .row-content::-webkit-scrollbar-thumb:hover {{ background:var(--text-faint); }}

        .project-card {{ background:var(--card-bg); border:1px solid var(--border);
            border-radius:var(--radius); width:200px;
            transition:transform .18s ease,border-color .18s ease,background .18s ease; }}
        .project-card:hover {{ transform:translateY(-3px); background:var(--card-bg-hover);
            border-color:var(--border-strong); box-shadow:var(--shadow); }}
        .screenshot-container {{ height:120px; background:var(--card-thumb-bg); }}
        .no-screenshot {{ opacity:.25; }}

        .badge {{ background:var(--overlay-pill-bg); border:1px solid var(--border); color:var(--text-dim);
            border-radius:6px; padding:2px 7px; backdrop-filter:blur(6px); }}
        .badge.cat-pinned,.badge.cat-recent,.badge.cat-research,.badge.cat-teaching,
        .badge.cat-tools,.badge.cat-puzzles,.badge.cat-hardware,.badge.cat-other,.badge.cat-home,.badge.cat-agents {{
            background:var(--overlay-pill-bg); color:var(--text); }}
        .badge.server {{ color:var(--green);
            background:color-mix(in srgb,var(--green) 18%, var(--surface));
            border-color:color-mix(in srgb,var(--green) 40%, transparent); }}

        .action-btn {{ border:1px solid transparent; border-radius:8px; color:var(--on-accent); }}
        .action-btn.run-btn {{ background:var(--green); }}
        .action-btn.run-btn:hover {{ background:var(--green-strong); }}
        .action-btn.both-btn {{ background:var(--surface-3); color:var(--text); border-color:var(--border-strong); }}
        .action-btn.both-btn:hover {{ background:var(--border-strong); }}
        .action-btn.gen-btn {{ background:var(--accent-2); color:var(--on-accent); }}
        .action-btn.gen-btn:hover {{ filter:brightness(1.1); }}

        .project-info h3 {{ font-weight:600; color:var(--text); -webkit-line-clamp:1; }}
        .one-liner {{ color:var(--text-faint); }}
        .pin-btn {{ background:var(--overlay-pill-bg); border:1px solid var(--border); }}
        .pin-btn.pinned {{ background:color-mix(in srgb,var(--c-pinned) 26%, var(--surface)); }}

        /* Feed view */
        .feed-container {{ display:flex; flex-direction:column; gap:14px; max-width:780px; margin:0 auto; }}
        .feed-card {{ display:flex; gap:16px; background:var(--card-bg); border:1px solid var(--border);
            border-radius:14px; padding:14px; transition:border-color .18s,background .18s; }}
        .feed-card:hover {{ border-color:var(--border-strong); background:var(--card-bg-hover); }}
        .feed-thumb {{ flex:0 0 45%; width:45%; aspect-ratio:16/10; align-self:stretch; min-height:170px;
            border-radius:10px; overflow:hidden;
            background:var(--card-thumb-bg); display:flex; align-items:center; justify-content:center; cursor:pointer; }}
        .feed-screenshot {{ width:100%; height:100%; object-fit:cover; }}
        .feed-body {{ flex:1; min-width:0; display:flex; flex-direction:column; gap:8px; }}
        .feed-head {{ display:flex; align-items:center; gap:10px; }}
        .feed-head h3 {{ font-size:16px; font-weight:700; color:var(--text); cursor:pointer; margin:0; }}
        .feed-head h3:hover {{ color:var(--accent); }}
        .feed-desc {{ font-size:13.5px; color:var(--text-dim); line-height:1.5; }}
        .feed-commit {{ display:flex; align-items:center; gap:8px; font-size:12.5px; color:var(--text-dim);
            background:var(--surface-2); border:1px solid var(--border); border-radius:8px; padding:6px 10px; }}
        .feed-commit .commit-label {{ text-transform:uppercase; font-size:10px; letter-spacing:.05em;
            color:var(--text-faint); border-right:1px solid var(--border); padding-right:8px; }}
        .feed-commit .commit-subject {{ flex:1; overflow:hidden; text-overflow:ellipsis;
            white-space:nowrap; color:var(--text); }}
        .feed-commit .commit-date {{ color:var(--text-faint); white-space:nowrap; }}
        .feed-changes {{ font-size:12.5px; color:var(--text-dim); }}
        .feed-changes summary {{ cursor:pointer; color:var(--text-faint); user-select:none; }}
        .feed-changes ul {{ margin:6px 0 0 18px; color:var(--text-dim); }}
        .feed-changes li {{ margin:2px 0; }}
        .feed-tags {{ display:flex; gap:6px; flex-wrap:wrap; }}
        .feed-tags .tag {{ display:inline-block; font-size:11px; color:var(--text-faint);
            background:var(--surface-2); border:1px solid var(--border); padding:2px 8px; border-radius:999px; }}
        .feed-actions {{ display:flex; align-items:center; gap:8px; margin-top:2px; flex-wrap:wrap; }}
        .feed-actions .action-btn {{ flex:0 0 auto; }}
        .feed-actions .open-btn {{ background:var(--surface-3); color:var(--text); border:1px solid var(--border-strong); }}
        .feed-actions .open-btn:hover {{ background:var(--border-strong); }}
        .feed-path {{ margin-left:auto; font-size:11px; color:var(--text-faint);
            font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}

        /* Table view */
        .table-container {{ width:100%; overflow-x:auto; border:1px solid var(--border); border-radius:12px;
            background:var(--surface); }}
        .data-table {{ width:100%; border-collapse:collapse; font-size:13px; }}
        .data-table thead th {{ position:sticky; top:0; background:var(--surface-2); color:var(--text-dim);
            text-align:left; font-weight:600; padding:10px 10px; border-bottom:1px solid var(--border);
            white-space:nowrap; user-select:none; }}
        .data-table th.sortable-th {{ cursor:pointer; }}
        .data-table th.sortable-th:hover {{ color:var(--text); }}
        .data-table th.sort-asc::after {{ content:' ↑'; color:var(--accent); }}
        .data-table th.sort-desc::after {{ content:' ↓'; color:var(--accent); }}
        .data-table tbody td {{ padding:9px 10px; border-bottom:1px solid var(--border); color:var(--text-dim);
            white-space:nowrap; }}
        .data-table tbody tr {{ cursor:pointer; transition:background .12s; }}
        .data-table tbody tr:hover {{ background:var(--surface-2); }}
        .data-table tbody tr:last-child td {{ border-bottom:none; }}
        .td-title {{ color:var(--text); font-weight:600; white-space:nowrap;
            max-width:clamp(160px,22vw,380px); overflow:hidden; text-overflow:ellipsis; }}
        .td-branch {{ max-width:180px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;
            font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }}
        .td-desc {{ color:var(--text-faint); max-width:340px; overflow:hidden;
            text-overflow:ellipsis; white-space:nowrap; }}
        .td-run {{ text-align:left; white-space:nowrap; }}
        .tbl-acts {{ display:inline-flex; align-items:center; gap:3px; vertical-align:middle; }}
        .td-run .action-btn, .tbl-run {{ display:inline-flex; vertical-align:middle; }}
        .tbl-run {{ padding:0; min-width:26px; width:26px; height:26px; font-size:12px; flex:0 0 auto; }}
        .action-btn.is-disabled,
        .action-btn:disabled,
        .td-run .action-btn.is-disabled,
        .td-run .action-btn:disabled {{
            background:var(--surface-2);
            color:var(--text-faint);
            border:1px solid var(--border);
            opacity:.4;
            cursor:not-allowed;
            filter:grayscale(1);
            transform:none;
            box-shadow:inset 0 1px 2px rgba(0,0,0,.22);
        }}
        .action-btn.is-disabled:hover,
        .action-btn:disabled:hover,
        .td-run .action-btn.is-disabled:hover,
        .td-run .action-btn:disabled:hover {{
            background:var(--surface-2);
            filter:grayscale(1);
        }}
        @keyframes btnBusyPulse {{
            0%, 100% {{ opacity:.92; }}
            50% {{ opacity:.45; }}
        }}
        .action-btn.is-busy, .mini-gen.is-busy, .pin-btn.is-busy {{
            cursor:wait !important;
            pointer-events:none;
            animation:btnBusyPulse 1s ease-in-out infinite;
        }}
        @keyframes btnEarlyPress {{
            0% {{ transform:scale(0.86); box-shadow:0 0 0 2px var(--green), inset 0 2px 4px rgba(0,0,0,.35); opacity:.95; filter:none; }}
            65% {{ transform:scale(0.96); box-shadow:0 0 0 1px var(--green), inset 0 1px 3px rgba(0,0,0,.28); opacity:.75; filter:grayscale(.35); }}
            100% {{ transform:none; box-shadow:inset 0 1px 2px rgba(0,0,0,.22); opacity:.4; filter:grayscale(1); }}
        }}
        .action-btn.just-done, .mini-gen.just-done {{
            animation:btnEarlyPress .55s ease-out forwards;
        }}

        .table-col-bar {{ display:flex; align-items:center; gap:8px 14px; flex-wrap:wrap;
            margin:0 0 10px; padding:8px 12px; background:var(--surface);
            border:1px solid var(--border); border-radius:10px; }}
        .table-bar-group {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap; flex:1 1 480px; min-width:0; }}
        .table-act-group {{ padding-left:12px; border-left:1px solid var(--border); }}
        @media (max-width: 1480px) {{
            .table-act-group {{ padding-left:0; border-left:none; padding-top:6px; border-top:1px solid var(--border); flex-basis:100%; }}
        }}
        .table-col-label {{ font-size:11px; font-weight:700; letter-spacing:.05em;
            text-transform:uppercase; color:var(--text-faint); white-space:nowrap; }}
        .table-col-chips {{ display:flex; align-items:center; gap:6px; flex-wrap:wrap; flex:1; min-width:0; }}
        .table-col-presets {{ display:flex; align-items:center; gap:6px; margin-left:auto; }}
        .fchip.col-chip, .fchip.col-preset {{ padding:4px 9px; font-size:11.5px; font-weight:600; }}
        .fchip.col-chip:not(.active) {{ opacity:.58; }}
        .fchip.col-chip:not(.active):hover {{ opacity:1; }}
        .fchip.col-preset {{ background:var(--surface-2); }}
        .act-guide {{ margin:0 0 10px; background:var(--surface); border:1px solid var(--border);
            border-radius:10px; overflow:hidden; }}
        .act-guide-table {{ width:100%; border-collapse:collapse; font-size:12.5px; }}
        .act-guide-table th {{ background:var(--surface-2); color:var(--text-faint); text-align:left;
            font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:.04em;
            padding:7px 12px; border-bottom:1px solid var(--border); }}
        .act-guide-table td {{ padding:6px 12px; border-bottom:1px solid var(--border); color:var(--text-dim); }}
        .act-guide-table tbody tr {{ cursor:pointer; }}
        .act-guide-table tbody tr:hover {{ background:var(--surface-2); }}
        .act-guide-table tbody tr:last-child td {{ border-bottom:none; }}
        .act-guide-table .ag-icon {{ width:44px; text-align:center; font-size:14px; }}
        .act-guide-table .ag-name {{ width:90px; font-weight:600; color:var(--text); white-space:nowrap; }}
        .act-guide-table .ag-state {{ width:64px; text-align:center; }}
        .act-guide-table .ag-state input {{ accent-color:var(--accent); cursor:pointer; }}
        .data-table.hide-act-clone [data-act="clone"],
        .data-table.hide-act-setup [data-act="setup"],
        .data-table.hide-act-run [data-act="run"],
        .data-table.hide-act-live [data-act="live"],
        .data-table.hide-act-github [data-act="github"],
        .data-table.hide-act-manage [data-act="manage"],
        .data-table.hide-act-catalogue [data-act="catalogue"],
        .data-table.hide-act-screenshot [data-act="screenshot"],
        .data-table.hide-act-commit [data-act="commit"],
        .data-table.hide-act-publish [data-act="publish"] {{ display:none !important; }}
        .data-table thead th.col-actions {{ position:sticky; right:0; z-index:3;
            background:var(--surface-2); border-left:1px solid var(--border);
            box-shadow:-8px 0 12px -10px rgba(0,0,0,.22); }}
        .data-table tbody td.col-actions {{ position:sticky; right:0; z-index:1;
            background:var(--surface); border-left:1px solid var(--border);
            box-shadow:-8px 0 12px -10px rgba(0,0,0,.22); }}
        .data-table tbody tr:hover td.col-actions {{ background:var(--surface-2); }}
        .data-table.hide-col-category .col-category,
        .data-table.hide-col-group .col-group,
        .data-table.hide-col-branch .col-branch,
        .data-table.hide-col-sync .col-sync,
        .data-table.hide-col-dirty .col-dirty,
        .data-table.hide-col-remote .col-remote,
        .data-table.hide-col-commit .col-commit,
        .data-table.hide-col-modified .col-modified,
        .data-table.hide-col-status .col-status,
        .data-table.hide-col-port .col-port,
        .data-table.hide-col-cat .col-cat,
        .data-table.hide-col-shot .col-shot {{ display:none; }}

        @media (max-width: 1240px) {{
            .td-branch {{ max-width:150px; }}
        }}
        @media (max-width: 1040px) {{
            .data-table thead th,
            .data-table tbody td {{ padding:8px 8px; }}
            .td-title {{ max-width:clamp(140px,28vw,300px); }}
        }}
        @media (max-width: 760px) {{
            .td-title {{ max-width:210px; }}
        }}

        footer {{ color:var(--text-faint); opacity:1; }}

        .notification {{ background:var(--surface-2); border:1px solid var(--border-strong); color:var(--text); }}
        .notification.success {{ background:var(--surface-2); border-color:color-mix(in srgb,var(--green) 50%, transparent); }}
        .notification.error {{ background:var(--surface-2); border-color:var(--danger); }}
        .notification.info {{ background:var(--surface-2); border-color:var(--accent); }}

        .toggle-switch {{ background:var(--surface-3); }}
        .toggle-label input:checked + .toggle-switch {{ background:var(--accent); }}
        .toggle-text {{ color:var(--text-faint); }}

        /* ===== Single wrapping grid + toolbar (Grid view) ===== */
        .grid-toolbar {{ display:flex; align-items:center; justify-content:space-between;
            gap:14px; flex-wrap:wrap; margin-bottom:18px; }}
        .filters-bar {{ display:flex; flex-direction:column; gap:10px; margin-bottom:16px; }}
        .filter-row {{ display:flex; align-items:flex-start; gap:10px; flex-wrap:wrap; }}
        .filter-row-label {{ font-size:11px; font-weight:700; letter-spacing:.04em; text-transform:uppercase;
            opacity:.45; padding-top:8px; min-width:64px; }}
        .filter-chips {{ display:flex; gap:8px; flex-wrap:wrap; }}
        .fchip {{ border:1px solid var(--border); background:var(--surface); color:var(--text-dim);
            padding:6px 12px; border-radius:999px; font-size:12.5px; font-weight:600; cursor:pointer;
            display:inline-flex; align-items:center; gap:6px; transition:all .15s; }}
        .fchip:hover {{ color:var(--text); border-color:var(--border-strong); }}
        .fchip.active {{ background:var(--text); color:var(--on-fchip); border-color:var(--text); }}
        .fchip-count {{ font-size:10.5px; opacity:.65; }}
        .sort-control {{ display:flex; align-items:center; gap:8px; color:var(--text-faint); font-size:12.5px; }}
        .sort-control select {{ background:var(--surface); border:1px solid var(--border); color:var(--text);
            border-radius:8px; padding:7px 10px; font-size:13px; cursor:pointer; outline:none; }}
        .sort-control select:focus {{ border-color:var(--accent); }}

        .card-grid {{ display:flex; flex-wrap:wrap; gap:14px; align-items:flex-start; }}
        .card-grid .project-card {{ width:210px; }}
        .filter-hidden {{ display:none !important; }}

        /* ===== Git status pills ===== */
        .gitline {{ display:flex; flex-wrap:wrap; gap:4px; margin-top:6px; }}
        .git-pill {{ font-size:10px; font-weight:600; padding:2px 6px; border-radius:5px;
            background:var(--git-pill-bg); color:var(--text-dim); border:1px solid var(--border);
            font-family:ui-monospace,SFMono-Regular,Menlo,monospace; white-space:nowrap; }}
        .git-pill.branch {{ color:var(--text); }}
        .git-pill.ahead {{ color:var(--git-ahead); border-color:color-mix(in srgb,var(--git-ahead) 38%, transparent); }}
        .git-pill.behind {{ color:var(--git-behind); border-color:color-mix(in srgb,var(--git-behind) 38%, transparent); }}
        .git-pill.dirty {{ color:var(--git-dirty); border-color:color-mix(in srgb,var(--git-dirty) 42%, transparent); }}
        .git-pill.clean {{ color:var(--green); }}
        .git-pill.pub {{ color:var(--git-pub); }}
        .git-pill.priv {{ color:var(--git-priv); }}
        .git-pill.no-remote, .git-pill.files {{ color:var(--text-faint); }}
        .git-pill.date {{ color:var(--text-faint); }}
        .gitline.not-repo {{ opacity:.85; }}

        /* Manage button (top-right, beside pin) */
        .manage-btn {{ position:absolute; top:6px; right:36px; background:var(--overlay-pill-bg);
            border:1px solid var(--border); border-radius:50%; width:26px; height:26px; cursor:pointer;
            opacity:0; transition:opacity .18s,transform .18s; font-size:12px; color:var(--text-dim);
            display:flex; align-items:center; justify-content:center; }}
        .project-card:hover .manage-btn {{ opacity:1; }}
        .manage-btn:hover {{ transform:scale(1.12); color:var(--text); }}
        .action-btn.manage-inline {{ background:var(--surface-3); color:var(--text); border:1px solid var(--border-strong); }}
        .action-btn.manage-inline:hover {{ background:var(--border-strong); }}

        /* Feed branches + table mono */
        .feed-branches {{ font-size:12px; color:var(--text-dim); }}
        .feed-branches summary {{ cursor:pointer; color:var(--text-faint); }}
        .feed-branches ul {{ margin:6px 0 0 18px; }}
        .feed-branches li {{ margin:2px 0; }}
        .feed-branches .b-sync {{ color:var(--text-faint); font-family:ui-monospace,Menlo,monospace; }}
        .feed-branches .b-gone {{ color:var(--git-behind); }} .feed-branches .b-ok {{ color:var(--green); }}
        .feed-branches .b-noup {{ color:var(--text-faint); }}
        .td-mono {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}

        /* ===== Manage modal ===== */
        .modal-overlay {{ position:fixed; inset:0; background:var(--modal-backdrop); backdrop-filter:blur(3px);
            display:none; align-items:center; justify-content:center; z-index:2000; padding:20px; }}
        .modal-overlay.open {{ display:flex; }}
        .modal {{ background:var(--surface); border:1px solid var(--border-strong); border-radius:16px;
            width:min(720px,100%); max-height:88vh; overflow:auto; box-shadow:var(--shadow); }}
        .modal-head {{ display:flex; align-items:center; justify-content:space-between; gap:12px;
            padding:18px 22px; border-bottom:1px solid var(--border); position:sticky; top:0;
            background:var(--surface); z-index:1; }}
        .modal-head h2 {{ font-size:17px; font-weight:700; color:var(--text); margin:0; }}
        .modal-head .modal-sub {{ font-size:12px; color:var(--text-faint);
            font-family:ui-monospace,Menlo,monospace; }}
        .modal-close {{ background:var(--surface-3); border:1px solid var(--border); color:var(--text);
            width:30px; height:30px; border-radius:8px; cursor:pointer; font-size:16px; }}
        .modal-close:hover {{ background:var(--border-strong); }}
        .modal-body {{ padding:18px 22px; display:flex; flex-direction:column; gap:18px; }}
        .modal-section {{ display:flex; flex-direction:column; gap:10px; }}
        .modal-section h3 {{ font-size:12px; text-transform:uppercase; letter-spacing:.05em;
            color:var(--text-faint); font-weight:700; margin:0; }}
        .quick-actions {{ display:flex; gap:8px; flex-wrap:wrap; }}
        .qbtn {{ border:1px solid var(--border-strong); background:var(--surface-2); color:var(--text);
            padding:8px 13px; border-radius:9px; font-size:13px; font-weight:600; cursor:pointer;
            display:inline-flex; align-items:center; gap:7px; }}
        .qbtn:hover {{ background:var(--surface-3); }}
        .qbtn.primary {{ background:var(--green); color:var(--on-accent); border-color:var(--green); }}
        .qbtn.primary:hover {{ background:var(--green-strong); }}
        .qbtn.accent {{ background:var(--accent); color:var(--on-accent); border-color:var(--accent); }}
        .form-grid {{ display:grid; grid-template-columns:120px 1fr; gap:10px 14px; align-items:center; }}
        .form-grid label {{ font-size:13px; color:var(--text-dim); }}
        .form-grid input, .form-grid select, .form-grid textarea {{
            background:var(--surface-2); border:1px solid var(--border); color:var(--text);
            border-radius:8px; padding:8px 10px; font-size:13px; outline:none; width:100%;
            font-family:inherit; }}
        .form-grid input:focus, .form-grid select:focus, .form-grid textarea:focus {{ border-color:var(--accent); }}
        .form-grid textarea {{ resize:vertical; min-height:48px; }}
        .form-row-full {{ grid-column:1 / -1; }}
        .modal-hint {{ font-size:11.5px; color:var(--text-faint); }}
        .screenshot-preview {{ max-width:100%; border-radius:10px; border:1px solid var(--border); margin-top:8px; }}
        .modal-md-list {{ display:flex; gap:8px; flex-wrap:wrap; }}
        .modal-md-list .qbtn {{ font-weight:500; font-size:12px; padding:6px 10px; }}

        /* ===== Port pills + Ports overview ===== */
        .port-pill {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:10px;
            font-weight:700; padding:2px 6px; border-radius:5px; background:var(--overlay-pill-bg);
            border:1px solid var(--border); color:var(--text-dim); white-space:nowrap; }}
        .port-pill.designated {{ color:var(--accent); border-color:color-mix(in srgb,var(--accent) 42%, transparent); }}
        .port-pill.auto {{ color:var(--text-faint); }}
        .port-pill.conflict {{ color:var(--on-accent); background:var(--danger); border-color:var(--danger); }}
        .port-pill.running {{ color:var(--on-accent); background:var(--green); border-color:var(--green); }}
        .feed-head .port-pill {{ margin-left:auto; }}
        .td-port .port-pill:not(.conflict):not(.running) {{ background:var(--surface-2); }}

        /* ===== Shutdown + legend buttons ===== */
        .shutdown-btn {{ border:1px solid var(--border); background:var(--surface); color:var(--text-faint);
            border-radius:10px; padding:7px 12px; font-size:12.5px; font-weight:600; cursor:pointer; }}
        .shutdown-btn:hover {{ border-color:var(--danger); color:var(--danger); }}
        .legend-btn {{ border:1px solid var(--border); background:var(--surface); color:var(--text-dim);
            border-radius:10px; padding:9px 13px; font-size:13px; font-weight:600; cursor:pointer; }}
        .legend-btn:hover {{ color:var(--text); border-color:var(--border-strong); }}

        /* ===== Live servers bar ===== */
        .live-bar {{ display:flex; align-items:center; gap:12px; flex-wrap:wrap;
            background:color-mix(in srgb,var(--green) 12%, var(--surface));
            border:1px solid color-mix(in srgb,var(--green) 35%, transparent);
            border-radius:10px; padding:10px 16px; margin-bottom:16px; }}
        .live-bar-label {{ font-size:12px; font-weight:700; color:var(--green); text-transform:uppercase;
            letter-spacing:.05em; white-space:nowrap; }}
        .live-bar-items {{ display:flex; gap:8px; flex-wrap:wrap; flex:1; }}
        .live-server-chip {{ display:inline-flex; align-items:center; gap:8px;
            background:var(--chip-live-bg); border:1px solid color-mix(in srgb,var(--green) 30%, transparent);
            border-radius:8px; padding:5px 10px; font-size:13px; color:var(--text); }}
        .live-server-chip a {{ color:var(--green); text-decoration:none; font-family:ui-monospace,Menlo,monospace; font-size:12px; }}
        .live-server-chip a:hover {{ text-decoration:underline; }}
        .live-server-stop {{ border:none; background:none; color:var(--text-faint); cursor:pointer;
            font-size:14px; padding:0 2px; line-height:1; }}
        .live-server-stop:hover {{ color:var(--danger); }}
        .live-bar-stopall {{ border:1px solid color-mix(in srgb,var(--danger) 50%, transparent);
            background:color-mix(in srgb,var(--danger) 12%, transparent); color:var(--danger); border-radius:8px;
            padding:5px 12px; font-size:12px; font-weight:600; cursor:pointer; white-space:nowrap; }}
        .live-bar-stopall:hover {{ background:color-mix(in srgb,var(--danger) 24%, transparent); }}

        /* ===== Legend panel ===== */
        .legend-panel {{ background:var(--surface); border:1px solid var(--border); border-radius:14px;
            padding:20px 22px; margin-bottom:18px; position:relative; }}
        .legend-close {{ position:absolute; top:12px; right:14px; cursor:pointer; font-size:18px;
            color:var(--text-faint); width:28px; height:28px; display:flex; align-items:center;
            justify-content:center; border-radius:6px; }}
        .legend-close:hover {{ background:var(--surface-3); color:var(--text); }}
        .legend-grid {{ display:grid; grid-template-columns:repeat(auto-fill,minmax(280px,1fr)); gap:22px; }}
        .legend-section {{ display:flex; flex-direction:column; gap:7px; }}
        .legend-title {{ font-size:11px; font-weight:700; text-transform:uppercase; letter-spacing:.05em;
            color:var(--text-faint); margin-bottom:4px; }}
        .legend-row {{ display:flex; align-items:center; gap:8px; font-size:12.5px; color:var(--text-dim); }}
        .legend-row span {{ flex-shrink:0; }}
        .legend-row b {{ color:var(--text); }}

        .port-overview-btn {{ border:1px solid var(--border); background:var(--surface); color:var(--text-dim);
            border-radius:10px; padding:9px 13px; font-size:13px; font-weight:600; cursor:pointer;
            display:inline-flex; align-items:center; gap:6px; text-decoration:none; }}
        .port-overview-btn:hover {{ color:var(--text); border-color:var(--border-strong); }}
        .port-overview-btn .badge-dot {{ width:8px; height:8px; border-radius:50%; background:var(--green); display:none; }}
        .port-overview-btn.has-conflict {{ border-color:var(--danger); color:var(--danger); }}

        .ports-table {{ width:100%; border-collapse:collapse; font-size:13px; }}
        .ports-table th {{ text-align:left; color:var(--text-faint); font-weight:600; font-size:11px;
            text-transform:uppercase; letter-spacing:.04em; padding:8px 10px; border-bottom:1px solid var(--border); }}
        .ports-table td {{ padding:9px 10px; border-bottom:1px solid var(--border); color:var(--text-dim); vertical-align:top; }}
        .ports-table tr:last-child td {{ border-bottom:none; }}
        .ports-table .p-num {{ font-family:ui-monospace,Menlo,monospace; font-weight:700; color:var(--text); }}
        .ports-table .p-proj {{ color:var(--text); }}
        .ports-table .p-proj .muted {{ color:var(--text-faint); }}
        .p-state {{ font-size:11px; font-weight:700; padding:2px 8px; border-radius:999px; }}
        .p-state.listening {{ color:var(--on-accent); background:var(--green); }}
        .p-state.free {{ color:var(--text-faint); background:var(--surface-3); }}
        .p-conflict {{ color:var(--danger); font-weight:700; font-size:11px; }}
        .ports-row.is-conflict td {{ background:color-mix(in srgb,var(--danger) 8%, transparent); }}
        .p-stop {{ border:1px solid var(--border-strong); background:var(--surface-2); color:var(--text);
            padding:4px 10px; border-radius:7px; font-size:12px; cursor:pointer; }}
        .p-stop:hover {{ background:var(--border-strong); }}
        .port-status-line {{ font-size:12px; color:var(--text-faint); margin-top:4px; }}

        /* Catalogue / Screenshot presence cells */
        .td-has {{ text-align:center; }}
        .has-yes {{ color:var(--green); font-weight:700; }}
        .has-no {{ color:var(--text-faint); }}
        .mini-gen {{ border:1px solid var(--border-strong); background:var(--surface-2); color:var(--text);
            border-radius:6px; padding:2px 8px; font-size:12px; cursor:pointer; }}
        .mini-gen:hover {{ background:var(--accent); color:var(--on-accent); border-color:var(--accent); }}
        .qbtn.gen {{ background:var(--accent-2); color:var(--on-accent); border-color:var(--accent-2); }}
        .qbtn.gen:hover {{ filter:brightness(1.1); }}
        .qbtn:disabled {{ opacity:.55; cursor:wait; }}
        .action-btn.pub-btn {{ background:#7c6af7; color:#fff; }}
        .action-btn.pub-btn:hover {{ filter:brightness(1.1); }}
        .publish-row {{ display:flex; gap:16px; align-items:center; flex-wrap:wrap; }}
        .publish-name-row {{ display:grid; grid-template-columns:140px 1fr; gap:10px 14px; align-items:center; }}
        .publish-name-row label {{ font-size:13px; color:var(--text-dim); }}
        .publish-name-row input {{
            background:var(--surface-2); border:1px solid var(--border); color:var(--text);
            border-radius:8px; padding:8px 10px; font-size:13px; outline:none; width:100%;
            font-family:ui-monospace,Menlo,monospace; }}
        .publish-name-row input:focus {{ border-color:var(--accent); }}
        .publish-name-row input:disabled {{ opacity:.6; }}
        .publish-choice {{ display:inline-flex; align-items:center; gap:6px; font-size:13px; color:var(--text-dim); cursor:pointer; }}
        .publish-choice input {{ width:auto; accent-color:var(--accent); }}
        .publish-log {{ margin:4px 0 0; padding-left:18px; font-size:12px; color:var(--text-dim); }}
        .publish-log .ok {{ color:var(--green); }}
        .publish-log .skip {{ color:var(--text-faint); }}
        .publish-log .err {{ color:var(--danger); }}
        .commit-opts {{ display:flex; flex-direction:column; gap:8px; }}
        .commit-files-head {{ display:flex; justify-content:space-between; align-items:center;
            font-size:12px; color:var(--text-faint); margin-top:4px; }}
        .commit-files {{ max-height:180px; overflow:auto; border:1px solid var(--border);
            border-radius:8px; padding:6px 8px; background:var(--surface-2); }}
        .commit-file {{ display:flex; align-items:center; gap:8px; font-size:12px;
            font-family:ui-monospace,Menlo,monospace; color:var(--text-dim); padding:3px 0; }}
        .commit-file input {{ width:auto; }}
        .commit-xy {{ width:2.2em; font-weight:700; color:var(--accent); flex-shrink:0; }}
        .commit-xy.untracked {{ color:var(--green); }}
        .action-btn.sync-btn {{ background:#3d8b6e; color:#fff; }}
        .action-btn.sync-btn:hover {{ filter:brightness(1.1); }}
        .action-btn.live-btn {{ background:var(--accent); color:var(--on-accent); text-decoration:none; display:inline-flex; align-items:center; justify-content:center; }}
        .action-btn.live-btn:hover {{ filter:brightness(1.1); }}
        .git-pill.live-link {{ color:var(--accent); background:color-mix(in srgb,var(--accent) 14%, transparent); border:1px solid color-mix(in srgb,var(--accent) 35%, transparent); text-decoration:none; font-weight:600; cursor:pointer; }}
        .git-pill.live-link:hover {{ background:color-mix(in srgb,var(--accent) 26%, transparent); text-decoration:none; }}
        .git-pill.stale {{ color:var(--text-faint); background:rgba(255,255,255,.04); border:1px dashed var(--border); }}
        .git-pill.agent-count {{ color:#d8b4fe; background:rgba(192,132,252,.14); }}
        .stale-toggle {{ display:inline-flex; align-items:center; gap:5px; user-select:none; }}
        .stale-toggle input {{ width:auto; margin:0; accent-color:var(--c-agents); cursor:pointer; }}
        .agent-wt-list {{ margin-top:6px; font-size:11.5px; color:var(--text-dim); }}
        .agent-wt-list summary {{ cursor:pointer; color:#d8b4fe; font-weight:600; user-select:none; list-style:none; }}
        .agent-wt-list summary::-webkit-details-marker {{ display:none; }}
        .agent-wt-list summary::after {{ content:' ▾'; opacity:.7; }}
        .agent-wt-list[open] summary::after {{ content:' ▴'; }}
        .agent-wt-list ul {{ list-style:none; margin:5px 0 0; padding:0; display:flex; flex-direction:column; gap:3px; max-height:130px; overflow:auto; }}
        .agent-wt-list li {{ display:flex; align-items:center; gap:4px; }}
        .agent-wt-list .wt-open {{ flex:1; display:flex; justify-content:space-between; align-items:center; gap:6px; background:var(--surface-2); border:1px solid var(--border); color:var(--text-dim); border-radius:6px; padding:3px 7px; font-size:11px; font-family:ui-monospace,Menlo,monospace; cursor:pointer; text-align:left; min-width:0; }}
        .agent-wt-list .wt-open:hover {{ border-color:var(--accent); color:var(--text); }}
        .agent-wt-list .wt-name {{ overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
        .agent-wt-list .wt-age {{ color:var(--text-faint); flex-shrink:0; font-size:10px; }}
        .agent-wt-list .wt-run {{ background:var(--green); color:#0a0a0b; border:none; border-radius:5px; padding:3px 6px; font-size:10px; font-weight:700; cursor:pointer; flex-shrink:0; }}
    </style>
</head>
<body>
    <div class="main-layout">
        <main class="main-content">
            <header>
                <div class="header-top">
                    <div>
                        <h1><img class="logo-dot" src="apple-touch-icon.png" alt="" width="22" height="22"> {header_heading}</h1>
                    </div>
                    <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap">
                        {header_right}
                        {theme_switcher_html}
                    </div>
                </div>
                <div class="controls">
                    <div class="search-box">
                        <input type="text" id="searchInput" placeholder="Search projects…" onkeyup="filterProjects()">
                    </div>
                    <div class="view-switcher">
                        {rows_view_btn}
                        <button class="view-btn" data-view="grid" onclick="switchView('grid')">▦ Grid</button>
                        <button class="view-btn" data-view="feed" onclick="switchView('feed')">☰ Feed</button>
                        <button class="view-btn" data-view="table" onclick="switchView('table')">▤ Table</button>
                    </div>
                    {extra_controls}
                </div>
            </header>

            <!-- Live servers bar: hidden when nothing is running -->
            <div id="liveBar" class="live-bar" style="display:none">
                <span class="live-bar-label">▶ Running</span>
                <div class="live-bar-items" id="liveBarItems"></div>
                <button class="live-bar-stopall" onclick="stopAllServers()">Stop all</button>
            </div>

            <!-- Legend -->
            <div id="legendPanel" class="legend-panel" style="display:none">
                <div class="legend-close" onclick="toggleLegend()">×</div>
                <div class="legend-grid">
                    <div class="legend-section">
                        <div class="legend-title">Git status (on every card)</div>
                        <div class="legend-row"><span class="git-pill branch">⎇ main</span> Current branch name</div>
                        <div class="legend-row"><span class="git-pill ahead">↑2</span> Commits ahead of remote (unpushed)</div>
                        <div class="legend-row"><span class="git-pill behind">↓1</span> Commits behind remote (need pull)</div>
                        <div class="legend-row"><span class="git-pill dirty">●3</span> Files with uncommitted changes</div>
                        <div class="legend-row"><span class="git-pill clean">✓</span> Working tree clean — nothing to commit</div>
                        <div class="legend-row"><span class="git-pill pub">🌐 public</span> Repo is public on GitHub</div>
                        <div class="legend-row"><span class="git-pill priv">🔒 private</span> Repo is private on GitHub</div>
                        <div class="legend-row"><span class="git-pill no-remote">⊘ local</span> No remote origin configured</div>
                        <div class="legend-row"><span class="git-pill date">9 days ago</span> Date of last commit</div>
                        <div class="legend-row"><span class="git-pill files">📁 5 items</span> Not a git repo — file count shown instead</div>
                    </div>
                    <div class="legend-section">
                        <div class="legend-title">Port pills (server status)</div>
                        <div class="legend-row"><span class="port-pill designated">:5173</span> Port set explicitly in catalogue.json</div>
                        <div class="legend-row"><span class="port-pill auto">:8080</span> Port auto-detected from project type</div>
                        <div class="legend-row"><span class="port-pill conflict">⚠ :8080</span> Same port used by another project — will conflict</div>
                        <div class="legend-row"><span class="port-pill running">:5173</span> Server is currently running on this port</div>
                    </div>
                    <div class="legend-section">
                        <div class="legend-title">Card badges (top-left corner)</div>
                        <div class="legend-row"><span class="badge catalogue">📋</span> Has a catalogue.json metadata file</div>
                        <div class="legend-row"><span class="badge server">▶</span> Has a launchable dev server</div>
                        <div class="legend-row"><span class="chip chip-tools">TOOLS</span> Category label (colored dot = category)</div>
                    </div>
                    <div class="legend-section">
                        <div class="legend-title">Card actions</div>
                        <div class="legend-row"><b>Click</b> → Open project in a new <span class="active-editor-name">Antigravity IDE</span> window</div>
                        <div class="legend-row"><b>▶ Run</b> → Start dev server + open in Chrome</div>
                        <div class="legend-row"><b>🚀 Both</b> → Open in <span class="active-editor-name">Antigravity IDE</span> + start server + Chrome</div>
                        <div class="legend-row"><b>⚙ Manage</b> → Edit catalogue, publish to GitHub, capture screenshot</div>
                        <div class="legend-row"><b>🐙 Publish</b> → git + catalogue + screenshot + GitHub (Pages optional)</div>
                        <div class="legend-row"><b>⬆ Commit</b> → Add, commit, and push uncommitted files</div>
                        <div class="legend-row"><b>📍</b> → Pin / unpin project (pinned stay at top)</div>
                    </div>
                </div>
            </div>

            <div class="filters-bar">
                <div class="filter-row">
                    <span class="filter-row-label">Location</span>
                    <div class="filter-chips loc-chips">{filter_chips_html}</div>
                </div>
                {vis_filters_block}
                {group_filters_block}
            </div>

            {rows_view_block}

            <div id="view-grid" class="view">
                <div class="grid-toolbar">
                    <div class="sort-control">
                        <label for="sortSelect">Sort</label>
                        <select id="sortSelect" onchange="sortGrid(this.value)">
                            <option value="recency">Recent activity</option>
                            <option value="commit">Last commit</option>
                            <option value="modified">Last modified</option>
                            <option value="alpha">Name A–Z</option>
                            <option value="alpha-desc">Name Z–A</option>
                            <option value="group">Group</option>
                        </select>
                    </div>
                </div>
                <div class="card-grid" id="cardGrid">{grid_cards_html}</div>
            </div>

            <div id="view-feed" class="view" style="display:none">
                {feed_html}
            </div>

            <div id="view-table" class="view" style="display:none">
                {table_html}
            </div>
            
            <footer>
                <p>Generated {datetime.now().strftime('%B %d, %Y at %H:%M')}</p>
            </footer>
        </main>
    </div>

    <!-- Manage modal -->
    <div class="modal-overlay" id="manageModal" onclick="if(event.target===this) closeManage()">
        <div class="modal">
            <div class="modal-head">
                <div>
                    <h2 id="mgTitle">Manage project</h2>
                    <div class="modal-sub" id="mgPath"></div>
                </div>
                <button class="modal-close" onclick="closeManage()">×</button>
            </div>
            <div class="modal-body">
                <div class="modal-section">
                    <h3>Open</h3>
                    <div class="quick-actions">
                        <button class="qbtn accent" onclick="mgOpenEditor('antigravity')">⚡ Open in Antigravity IDE</button>
                        <button class="qbtn" onclick="mgOpenEditor('cursor')">📂 Open in Cursor</button>
                        <button class="qbtn" id="mgReadmeBtn" onclick="mgOpenReadme()">📖 Open README</button>
                        <button class="qbtn primary" id="mgRunBtn" onclick="mgRun()" style="display:none">▶ Open webpage / server</button>
                    </div>
                    <div class="modal-md-list" id="mgMdList"></div>
                </div>

                <div class="modal-section" id="mgCommitSection" style="display:none">
                    <h3>Commit &amp; push</h3>
                    <div class="modal-hint" id="mgCommitStatus">No local git changes.</div>
                    <div class="quick-actions">
                        <button class="qbtn primary" id="mgCommitBtn" onclick="mgCommitPush()" title="Stage selected files, commit, and push">⬆ Commit &amp; push</button>
                        <button class="qbtn" id="mgCommitOptsBtn" onclick="mgToggleCommitOpts()">Options</button>
                    </div>
                    <div id="mgCommitOpts" class="commit-opts" style="display:none">
                        <label class="publish-choice"><input type="checkbox" id="mgIncUntracked" checked> Include untracked files</label>
                        <label class="publish-choice"><input type="checkbox" id="mgDoPush" checked> Push after commit</label>
                        <div class="publish-name-row" style="margin-top:8px">
                            <label for="mgCommitMsg">Commit message</label>
                            <input id="mgCommitMsg" type="text" placeholder="Update project" autocomplete="off">
                        </div>
                        <div class="commit-files-head">
                            <span>Files to include</span>
                            <span>
                                <button type="button" class="mini-gen" onclick="mgCommitSelect(true)">all</button>
                                <button type="button" class="mini-gen" onclick="mgCommitSelect(false)">none</button>
                            </span>
                        </div>
                        <div id="mgCommitFiles" class="commit-files"></div>
                    </div>
                    <ol id="mgCommitLog" class="publish-log" style="display:none"></ol>
                </div>

                <div class="modal-section">
                    <h3>Publish to GitHub</h3>
                    <div class="modal-hint" id="mgPubStatus">Recommended defaults are filled from the project type (static → public + Pages; backend → private).</div>
                    <div class="publish-name-row">
                        <label for="mgRepoName">GitHub repo name</label>
                        <input id="mgRepoName" type="text" placeholder="repo-name" autocomplete="off" spellcheck="false">
                    </div>
                    <div class="modal-hint" id="mgRepoNameHint">This is the GitHub repository name (not the catalogue title). Local folder stays the same.</div>
                    <div class="publish-row">
                        <label class="publish-choice"><input type="radio" name="mgVis" value="public"> 🌐 Public</label>
                        <label class="publish-choice"><input type="radio" name="mgVis" value="private" checked> 🔒 Private</label>
                        <label class="publish-choice"><input type="checkbox" id="mgPages"> GitHub Pages</label>
                    </div>
                    <div class="quick-actions">
                        <button class="qbtn primary" id="mgPublishCustomBtn" onclick="mgPublish(false)" title="Create or update the GitHub repo using the name, visibility, and Pages above, plus catalogue/screenshot already in the folder">✨ Create repo with these settings</button>
                        <button class="qbtn" id="mgPublishBtn" onclick="mgPublish(true)" title="Ignore the form and use recommended name, visibility, and Pages">🚀 Publish with defaults</button>
                        <button class="qbtn" id="mgPublishResetBtn" onclick="mgFillPublishDefaults()" title="Put the recommended name, visibility, and Pages back into the form">Reset form</button>
                    </div>
                    <div class="modal-hint">Green button uses the repo name, public/private, and Pages above (and any catalogue/screenshot already saved). Defaults ignores the form. Requires <code>gh auth login</code>.</div>
                    <ol id="mgPubLog" class="publish-log" style="display:none"></ol>
                </div>

                <div class="modal-section">
                    <h3>Auto-generate (local only)</h3>
                    <div class="quick-actions">
                        <button class="qbtn gen" id="mgGenAllBtn" onclick="mgGenerateAll()" title="Create catalogue.json AND capture a screenshot in one step">✨ Auto-generate catalogue + screenshot</button>
                    </div>
                    <div class="modal-hint">Creates <code>catalogue.json</code> (from folder/README/git/server) and, for runnable projects, captures <code>screenshot.png</code> — does not create a GitHub repo.</div>
                </div>

                <div class="modal-section">
                    <h3>Screenshot</h3>
                    <div class="quick-actions">
                        <button class="qbtn accent" id="mgShotBtn" onclick="mgCapture()">📸 Capture small screenshot</button>
                        <button class="qbtn gen" id="mgPromptBtn" type="button" onclick="mgBuildImagePrompt()">🎨 Image gen prompt</button>
                    </div>
                    <div class="modal-hint">Starts the project's server (if any), captures the page, resizes it small, and saves <code>screenshot.png</code> in the project — or build a tailored prompt for a generated cover image.</div>
                    <div id="mgPromptPanel" style="display:none; margin-top:6px;">
                        <textarea id="mgImagePrompt" rows="5" placeholder="Click 'Image gen prompt' to draft a prompt from this project's metadata…" style="width:100%; background:var(--surface-2); border:1px solid var(--border); color:var(--text); border-radius:8px; padding:8px 10px; font-size:12.5px; line-height:1.45; font-family:inherit; resize:vertical;"></textarea>
                        <div class="quick-actions" style="margin-top:6px;">
                            <button class="qbtn primary" type="button" onclick="mgCopyImagePrompt()">📋 Copy prompt</button>
                            <button class="qbtn" type="button" onclick="mgBuildImagePrompt(true)">↻ Refresh from fields</button>
                        </div>
                        <div class="modal-hint" style="margin-top:4px;">Paste into Gemini / Nano Banana / Antigravity / ChatGPT, then save the result as <code>screenshot.png</code> in the project folder.</div>
                    </div>
                    <img id="mgShotPreview" class="screenshot-preview" style="display:none" alt="screenshot preview">
                </div>

                <div class="modal-section">
                    <h3>Catalogue.json</h3>
                    <div class="form-grid">
                        <label>Title</label><input id="mgF_title" type="text" placeholder="Project title">
                        <label>One-liner</label><input id="mgF_oneLiner" type="text" placeholder="Short tagline">
                        <label>Description</label><textarea id="mgF_description" placeholder="Longer description"></textarea>
                        <label>Demo URL</label><input id="mgF_demoUrl" type="text" placeholder="https://… (optional)">
                        <label>Categories</label><input id="mgF_categories" type="text" placeholder="comma,separated">
                        <label>Tags</label><input id="mgF_tags" type="text" placeholder="comma,separated">
                        <label>Kind</label>
                        <select id="mgF_kind"><option>project</option><option>longform</option><option>page</option></select>
                        <label>Status</label>
                        <select id="mgF_status"><option>active</option><option>published</option><option>draft</option><option>archived</option></select>
                        <label>Server type</label>
                        <select id="mgF_serverType">
                            <option value="">(auto-detect)</option>
                            <option value="static">static</option>
                            <option value="node">node</option>
                            <option value="liveserver">liveserver</option>
                            <option value="python">python</option>
                            <option value="custom">custom</option>
                        </select>
                        <label>Server port</label>
                        <div style="display:flex; gap:8px; align-items:center">
                            <input id="mgF_serverPort" type="number" placeholder="e.g. 5173" style="flex:1">
                            <button class="qbtn" type="button" onclick="mgSuggestPort()" title="Find a free, non-conflicting port">🎲 Suggest</button>
                        </div>
                        <label>Server command</label><input id="mgF_serverCommand" type="text" placeholder="(custom) e.g. npm run dev">
                        <label class="form-row-full" style="display:flex;gap:8px;align-items:center">
                            <input id="mgF_autoStart" type="checkbox" style="width:auto"> Auto-start server with "Open both"
                        </label>
                    </div>
                    <div class="quick-actions">
                        <button class="qbtn accent" onclick="mgSaveCatalogue()">💾 Save catalogue.json</button>
                        <button class="qbtn gen" onclick="mgAutogen()" title="Fill from folder name, README, git remote, and detected server">✨ Auto-fill from project</button>
                        <span class="modal-hint" id="mgSaveHint"></span>
                    </div>
                    <div class="modal-hint">Auto-fill suggests values from the folder; review, then Save. "Auto-generate everything" below also captures a screenshot.</div>
                </div>

                <div class="modal-section" style="border-top:1px solid rgba(255,255,255,0.08); padding-top:12px;">
                    <h3>Hide from Dashboard</h3>
                    <div class="quick-actions">
                        <button class="qbtn" id="mgIgnoreBtn" type="button" onclick="mgIgnoreFolderClick()" style="border-color:rgba(248,113,113,0.35); color:#fca5a5;">🙈 Ignore &amp; hide folder</button>
                        <span class="modal-hint" id="mgIgnoreHint">Adds folder to <code>.ignoreFolders</code> (2-step confirm)</span>
                    </div>
                </div>
            </div>
        </div>
    </div>

    <!-- Ports overview modal -->
    <div class="modal-overlay" id="portsModal" onclick="if(event.target===this) closePorts()">
        <div class="modal">
            <div class="modal-head">
                <div>
                    <h2>Ports</h2>
                    <div class="modal-sub" id="portsSummary">Designated server ports across your projects</div>
                </div>
                <div style="display:flex; gap:8px; align-items:center">
                    <button class="qbtn" onclick="loadPorts()">↻ Refresh</button>
                    <button class="modal-close" onclick="closePorts()">×</button>
                </div>
            </div>
            <div class="modal-body">
                <div id="portsTableWrap"><div class="modal-hint">Loading…</div></div>
            </div>
        </div>
    </div>

    <script>
        const isLocalServer = window.location.protocol === 'http:' && window.location.hostname === 'localhost';
        const PUBLIC_PAGE = {public_page_js};
        const HAS_GROUP_ROWS = {has_group_rows};
        const REPO_GROUPS = {groups_json};
        let mgPath = null;

        function persistRepoGroups(okMsg) {{
            if (!isLocalServer) {{
                showNotification('Run the launcher server to save groups', 'info');
                return Promise.resolve();
            }}
            const body = Object.assign({{ regenerate: false }}, REPO_GROUPS);
            return fetch('/save-repo-groups', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify(body),
            }}).then(r => r.json()).then(d => {{
                if (d.status === 'ok') showNotification(okMsg || 'Groups saved', 'success');
                else showNotification(d.message || 'Could not save groups', 'error');
                return d;
            }}).catch(() => showNotification('Could not save groups', 'error'));
        }}

        function changeProjectGroup(sel, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            const repo = sel.getAttribute('data-repo');
            const gid = sel.value;
            const label = (sel.options[sel.selectedIndex] && sel.options[sel.selectedIndex].textContent) || '';
            if (!repo || !Array.isArray(REPO_GROUPS.columns)) return;
            REPO_GROUPS.columns.forEach(c => {{
                c.names = (c.names || []).filter(n => n !== repo);
            }});
            let dest = REPO_GROUPS.columns.find(c => String(c.id) === String(gid));
            if (!dest) dest = REPO_GROUPS.columns.find(c => c.id === 'general');
            if (dest) dest.names.push(repo);
            const row = sel.closest('.searchable');
            if (row) {{
                row.setAttribute('data-group', gid);
                row.setAttribute('data-group-label', label);
            }}
            const cell = sel.closest('td');
            if (cell) cell.setAttribute('data-sort', label.toLowerCase());
            persistRepoGroups('Moved to ' + label);
        }}
        
        function filterProjects() {{
            const term = document.getElementById('searchInput').value.toLowerCase().trim();
            document.querySelectorAll('.searchable').forEach(el => {{
                const hay = (el.getAttribute('data-search') || '').toLowerCase();
                el.classList.toggle('search-hidden', !!term && !hay.includes(term));
            }});
            applyRowVisibility();
        }}
        
        function switchView(name) {{
            ['rows', 'grid', 'feed', 'table'].forEach(v => {{
                const el = document.getElementById('view-' + v);
                if (el) el.style.display = (v === name) ? '' : 'none';
            }});
            document.body.classList.toggle('view-table', name === 'table');
            document.querySelectorAll('.view-btn').forEach(b =>
                b.classList.toggle('active', b.getAttribute('data-view') === name));
            try {{ localStorage.setItem('dashboardView', name); }} catch (e) {{}}
        }}
        
        const TABLE_COL_KEYS = ['category', 'group', 'branch', 'sync', 'dirty', 'remote', 'commit', 'modified', 'status', 'port', 'cat', 'shot'];
        const TABLE_COL_STORAGE = 'dashboardTableCols';
        function defaultVisibleTableCols() {{
            const w = window.innerWidth || 1440;
            if (w <= 760) return ['dirty', 'remote'];
            if (w <= 1040) return ['category', 'dirty', 'remote', 'port'];
            if (w <= 1240) return ['category', 'dirty', 'remote', 'commit', 'port'];
            if (w <= 1440) return ['category', 'group', 'branch', 'sync', 'dirty', 'remote', 'commit', 'port', 'cat', 'shot'];
            return TABLE_COL_KEYS.slice();
        }}
        let visibleTableCols = (function() {{
            try {{
                const raw = localStorage.getItem(TABLE_COL_STORAGE);
                if (raw) {{
                    const parsed = JSON.parse(raw);
                    if (Array.isArray(parsed)) {{
                        return new Set(parsed.filter(k => TABLE_COL_KEYS.includes(k)));
                    }}
                }}
            }} catch (e) {{}}
            return new Set(defaultVisibleTableCols());
        }})();
        function applyTableCols() {{
            const table = document.getElementById('dataTable');
            if (table) {{
                TABLE_COL_KEYS.forEach(k => {{
                    table.classList.toggle('hide-col-' + k, !visibleTableCols.has(k));
                }});
            }}
            document.querySelectorAll('#tableColBar .col-chip').forEach(btn => {{
                const k = btn.getAttribute('data-col');
                const on = visibleTableCols.has(k);
                btn.classList.toggle('active', on);
                btn.setAttribute('aria-pressed', on ? 'true' : 'false');
            }});
        }}
        function saveTableCols() {{
            try {{ localStorage.setItem(TABLE_COL_STORAGE, JSON.stringify(Array.from(visibleTableCols))); }} catch (e) {{}}
        }}
        function toggleTableCol(key) {{
            if (!TABLE_COL_KEYS.includes(key)) return;
            if (visibleTableCols.has(key)) visibleTableCols.delete(key);
            else visibleTableCols.add(key);
            saveTableCols();
            applyTableCols();
        }}
        function setTableColPreset(preset) {{
            if (preset === 'all') visibleTableCols = new Set(TABLE_COL_KEYS);
            else visibleTableCols = new Set(['dirty', 'remote', 'port']);
            saveTableCols();
            applyTableCols();
        }}

        const TABLE_ACT_KEYS = ['clone', 'setup', 'run', 'live', 'github', 'manage', 'catalogue', 'screenshot', 'commit', 'publish'];
        const TABLE_ACT_STORAGE = 'dashboardTableActsV2';
        let visibleTableActs = (function() {{
            try {{
                const raw = localStorage.getItem(TABLE_ACT_STORAGE);
                if (raw) {{
                    const parsed = JSON.parse(raw);
                    if (Array.isArray(parsed)) {{
                        return new Set(parsed.filter(k => TABLE_ACT_KEYS.includes(k)));
                    }}
                }}
            }} catch (e) {{}}
            return new Set(TABLE_ACT_KEYS);
        }})();
        function applyTableActs() {{
            const table = document.getElementById('dataTable');
            if (table) {{
                TABLE_ACT_KEYS.forEach(k => {{
                    table.classList.toggle('hide-act-' + k, !visibleTableActs.has(k));
                }});
            }}
            document.querySelectorAll('#tableActBar .act-chip').forEach(btn => {{
                const k = btn.getAttribute('data-act-toggle');
                const on = visibleTableActs.has(k);
                btn.classList.toggle('active', on);
                btn.setAttribute('aria-pressed', on ? 'true' : 'false');
            }});
            document.querySelectorAll('#actGuide [data-act-cb]').forEach(cb => {{
                const k = cb.getAttribute('data-act-cb');
                cb.checked = visibleTableActs.has(k);
            }});
        }}
        function saveTableActs() {{
            try {{ localStorage.setItem(TABLE_ACT_STORAGE, JSON.stringify(Array.from(visibleTableActs))); }} catch (e) {{}}
        }}
        function toggleTableAct(key) {{
            if (!TABLE_ACT_KEYS.includes(key)) return;
            if (visibleTableActs.has(key)) visibleTableActs.delete(key);
            else visibleTableActs.add(key);
            saveTableActs();
            applyTableActs();
        }}
        function setTableActPreset(preset) {{
            if (preset === 'all') visibleTableActs = new Set(TABLE_ACT_KEYS);
            saveTableActs();
            applyTableActs();
        }}
        function toggleActGuide(forceOpen) {{
            const el = document.getElementById('actGuide');
            const btn = document.getElementById('actGuideBtn');
            if (!el) return;
            const open = (typeof forceOpen === 'boolean') ? forceOpen : (el.style.display === 'none');
            el.style.display = open ? '' : 'none';
            if (btn) {{
                btn.setAttribute('aria-expanded', open ? 'true' : 'false');
                btn.classList.toggle('active', open);
            }}
            try {{ localStorage.setItem('dashboardActGuideOpen', open ? 'true' : 'false'); }} catch (e) {{}}
        }}

        const TABLE_SORT_STORAGE = 'dashboardTableSort';
        let sortState = {{ col: null, dir: 'asc', type: 'text' }};
        function sortTable(col, type, forcedDir) {{
            const table = document.getElementById('dataTable');
            if (!table) return;
            const tbody = table.tBodies[0];
            if (!tbody) return;
            const ths = table.querySelectorAll('thead th');
            if (typeof col !== 'number' || col < 0 || col >= ths.length) return;
            const rows = Array.from(tbody.querySelectorAll('tr'));
            // Numeric/date columns default to descending (most recent / largest
            // first); text columns default to ascending. Re-clicking toggles.
            let dir;
            if (forcedDir === 'asc' || forcedDir === 'desc') {{
                dir = forcedDir;
            }} else if (sortState.col === col) {{
                dir = sortState.dir === 'asc' ? 'desc' : 'asc';
            }} else {{
                dir = (type === 'num') ? 'desc' : 'asc';
            }}
            sortState = {{ col, dir, type: type === 'num' ? 'num' : 'text' }};
            try {{ localStorage.setItem(TABLE_SORT_STORAGE, JSON.stringify(sortState)); }} catch (e) {{}}
            rows.sort((a, b) => {{
                const ac = a.children[col], bc = b.children[col];
                let av, bv;
                if (sortState.type === 'num') {{
                    av = parseFloat((ac && ac.getAttribute('data-sort')) || '0');
                    bv = parseFloat((bc && bc.getAttribute('data-sort')) || '0');
                }} else {{
                    av = (ac && ac.hasAttribute('data-sort') ? ac.getAttribute('data-sort') : ((ac && ac.textContent) || '')).trim().toLowerCase();
                    bv = (bc && bc.hasAttribute('data-sort') ? bc.getAttribute('data-sort') : ((bc && bc.textContent) || '')).trim().toLowerCase();
                }}
                if (av < bv) return dir === 'asc' ? -1 : 1;
                if (av > bv) return dir === 'asc' ? 1 : -1;
                return 0;
            }});
            rows.forEach(r => tbody.appendChild(r));
            ths.forEach((th, i) => {{
                th.classList.remove('sort-asc', 'sort-desc');
                if (i === col) th.classList.add(dir === 'asc' ? 'sort-asc' : 'sort-desc');
            }});
        }}
        
        let locFilter = 'all';
        let visFilter = 'all';
        let groupFilter = 'all';
        let showAgents = (function() {{
            try {{
                const saved = localStorage.getItem('dashboardShowAgents');
                if (saved === 'false') return false;
                if (saved === 'true') return true;
            }} catch (e) {{}}
            return true;
        }})();
        let showStaleAgents = (function() {{
            try {{
                return localStorage.getItem('dashboardShowStaleAgents') === 'true';
            }} catch (e) {{}}
            return false;
        }})();
        function setFilter(btn, filter) {{
            locFilter = filter;
            try {{ localStorage.setItem('dashboardLocFilter', filter); }} catch (e) {{}}
            document.querySelectorAll('.loc-chips .fchip:not(.stale-toggle)').forEach(b => b.classList.toggle('active', b === btn));
            applyFilters();
        }}
        function setVisFilter(btn, filter) {{
            visFilter = filter;
            try {{ localStorage.setItem('dashboardVisFilter', filter); }} catch (e) {{}}
            document.querySelectorAll('.vis-chips .fchip').forEach(b => b.classList.toggle('active', b === btn));
            applyFilters();
        }}
        function toggleAgents(show) {{
            showAgents = !!show;
            try {{ localStorage.setItem('dashboardShowAgents', showAgents ? 'true' : 'false'); }} catch (e) {{}}
            const lbl = document.querySelector('.agents-toggle');
            if (lbl) lbl.classList.toggle('active', showAgents);
            const cb = document.getElementById('showAgents');
            if (cb) cb.checked = showAgents;
            applyFilters();
        }}
        function toggleStaleAgents(show) {{
            showStaleAgents = !!show;
            try {{ localStorage.setItem('dashboardShowStaleAgents', showStaleAgents ? 'true' : 'false'); }} catch (e) {{}}
            const lbl = document.querySelector('.stale-toggle:not(.agents-toggle)');
            if (lbl) lbl.classList.toggle('active', showStaleAgents);
            const cb = document.getElementById('showStaleAgents');
            if (cb) cb.checked = showStaleAgents;
            applyFilters();
        }}
        function setGroupFilter(btn, filter) {{
            groupFilter = filter;
            try {{ localStorage.setItem('dashboardGroupFilter', filter); }} catch (e) {{}}
            document.querySelectorAll('.group-chips .fchip').forEach(b => b.classList.toggle('active', b === btn));
            applyFilters();
        }}
        function applyFilters() {{
            document.querySelectorAll('.project-card, .feed-card, .table-row').forEach(el => {{
                let locOk;
                if (locFilter === 'all') locOk = true;
                else if (locFilter === '__pinned') locOk = el.getAttribute('data-pinned') === 'true';
                else if (locFilter === '__local') locOk = el.getAttribute('data-source') !== 'github';
                else locOk = el.getAttribute('data-category') === locFilter;
                const vis = el.getAttribute('data-visibility') || 'local';
                let visOk;
                if (visFilter === 'all') visOk = true;
                else if (visFilter === 'public') visOk = vis === 'public';
                else visOk = vis !== 'public';
                const groupOk = groupFilter === 'all' || el.getAttribute('data-group') === groupFilter;
                const agentOk = showAgents || locFilter === 'AGENTS' || el.getAttribute('data-category') !== 'AGENTS';
                const staleOk = showStaleAgents || el.getAttribute('data-stale') !== 'true';
                el.classList.toggle('filter-hidden', !(locOk && visOk && groupOk && agentOk && staleOk));
            }});
            applyRowVisibility();
        }}
        function applyRowVisibility() {{
            document.querySelectorAll('#groupRows .category-row').forEach(row => {{
                const gid = row.getAttribute('data-group-id') || '';
                const groupOk = groupFilter === 'all' || gid === groupFilter;
                const visible = row.querySelectorAll('.project-card:not(.filter-hidden):not(.search-hidden)').length;
                row.classList.toggle('filter-hidden', !groupOk || visible === 0);
            }});
        }}
        
        function sortGrid(mode) {{
            try {{ localStorage.setItem('dashboardGridSort', mode); }} catch (e) {{}}
            const sel = document.getElementById('sortSelect');
            if (sel && sel.value !== mode) sel.value = mode;
            const grid = document.getElementById('cardGrid');
            if (!grid) return;
            const cards = Array.from(grid.querySelectorAll('.project-card'));
            const num = (c, a) => parseFloat(c.getAttribute(a) || '0');
            const nm = c => (c.getAttribute('data-name') || '');
            cards.sort((a, b) => {{
                switch (mode) {{
                    case 'alpha': return nm(a).localeCompare(nm(b));
                    case 'alpha-desc': return nm(b).localeCompare(nm(a));
                    case 'group': return (a.getAttribute('data-group-label') || '').localeCompare(b.getAttribute('data-group-label') || '');
                    case 'commit': return num(b, 'data-commit') - num(a, 'data-commit');
                    case 'modified': return num(b, 'data-mtime') - num(a, 'data-mtime');
                    default: return Math.max(num(b,'data-commit'), num(b,'data-mtime'))
                                  - Math.max(num(a,'data-commit'), num(a,'data-mtime'));
                }}
            }});
            cards.forEach(c => grid.appendChild(c));
        }}
        
        /* ---- Manage modal ---- */
        function setVal(id, v) {{ const e = document.getElementById(id); if (e) e.value = v; }}
        function closeManage() {{ document.getElementById('manageModal').classList.remove('open'); }}
        
        let mgIgnoreArmed = false;
        let mgIgnoreTimer = null;

        function mgResetIgnoreBtn() {{
            mgIgnoreArmed = false;
            if (mgIgnoreTimer) {{ clearTimeout(mgIgnoreTimer); mgIgnoreTimer = null; }}
            const btn = document.getElementById('mgIgnoreBtn');
            const hint = document.getElementById('mgIgnoreHint');
            if (btn) {{
                btn.textContent = '🙈 Ignore & hide folder';
                btn.style.background = '';
                btn.style.borderColor = 'rgba(248,113,113,0.35)';
                btn.style.color = '#fca5a5';
            }}
            if (hint) hint.innerHTML = 'Adds folder to <code>.ignoreFolders</code> (2-step confirm)';
        }}

        function mgIgnoreFolderClick() {{
            if (!mgPath) return;
            const folder = mgPath.split('/').pop();
            const btn = document.getElementById('mgIgnoreBtn');
            const hint = document.getElementById('mgIgnoreHint');
            if (!mgIgnoreArmed) {{
                mgIgnoreArmed = true;
                if (btn) {{
                    btn.textContent = '⚠ Confirm: hide "' + folder + '"';
                    btn.style.background = 'rgba(239,68,68,0.22)';
                    btn.style.borderColor = '#ef4444';
                    btn.style.color = '#fecaca';
                }}
                if (hint) hint.textContent = 'Click again within 4s to confirm';
                mgIgnoreTimer = setTimeout(mgResetIgnoreBtn, 4000);
                return;
            }}
            const targetPath = mgPath;
            mgResetIgnoreBtn();
            if (!isLocalServer) {{
                if (hint) hint.textContent = 'Requires local server';
                return;
            }}
            fetch('/ignore-folder', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ path: targetPath }})
            }}).then(r => r.json()).then(res => {{
                if (res.status === 'ok') {{
                    // Hide matching cards and table rows immediately in the DOM
                    document.querySelectorAll('[data-path]').forEach(el => {{
                        if (el.getAttribute('data-path') === targetPath) el.style.display = 'none';
                    }});
                    document.querySelectorAll('.project-card, .data-table tbody tr').forEach(el => {{
                        const attr = el.getAttribute('onclick') || '';
                        const btnHtml = el.innerHTML || '';
                        if (attr.includes(targetPath) || btnHtml.includes("openManage('" + targetPath + "'")) {{
                            el.style.display = 'none';
                        }}
                    }});
                    closeManage();
                    if (typeof showToast === 'function') {{
                        showToast('Ignored "' + res.folder + '" (added to .ignoreFolders)');
                    }}
                }} else {{
                    if (hint) hint.textContent = res.message || 'Failed to ignore folder';
                }}
            }}).catch(err => {{
                if (hint) hint.textContent = 'Error: ' + err;
            }});
        }}

        function openManage(path, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            mgPath = path;
            document.getElementById('mgPath').textContent = path;
            document.getElementById('mgTitle').textContent = 'Manage · ' + path.split('/').pop();
            document.getElementById('mgShotPreview').style.display = 'none';
            const pp = document.getElementById('mgPromptPanel');
            const pb = document.getElementById('mgImagePrompt');
            if (pp) pp.style.display = 'none';
            if (pb) pb.value = '';
            document.getElementById('mgSaveHint').textContent = '';
            mgResetIgnoreBtn();
            document.getElementById('mgMdList').innerHTML = '';
            document.getElementById('mgRunBtn').style.display = 'none';
            if (isLocalServer) {{
                fetch('/project-info?path=' + encodeURIComponent(path)).then(r => r.json()).then(info => {{
                    const c = info.catalogue || {{}};
                    setVal('mgF_title', c.title || info.name || '');
                    setVal('mgF_oneLiner', c.oneLiner || '');
                    setVal('mgF_description', c.description || '');
                    setVal('mgF_demoUrl', c.demoUrl || '');
                    setVal('mgF_categories', (c.categories || []).join(', '));
                    setVal('mgF_tags', (c.tags || []).join(', '));
                    setVal('mgF_kind', c.kind || 'project');
                    setVal('mgF_status', c.status || 'active');
                    const srv = c.server || {{}};
                    setVal('mgF_serverType', srv.type || '');
                    setVal('mgF_serverPort', srv.port || '');
                    setVal('mgF_serverCommand', srv.command || '');
                    document.getElementById('mgF_autoStart').checked = !!srv.autoStart;
                    const list = document.getElementById('mgMdList');
                    (info.md_files || []).forEach(f => {{
                        const b = document.createElement('button');
                        b.className = 'qbtn'; b.textContent = '📄 ' + f;
                        b.onclick = () => mgOpenFile(f);
                        list.appendChild(b);
                    }});
                    if (info.runnable) {{
                        const rb = document.getElementById('mgRunBtn');
                        rb.style.display = '';
                        rb.textContent = '▶ Open webpage (' + (info.server_url || 'server') + ')';
                    }}
                    document.getElementById('mgReadmeBtn').style.opacity = info.readme ? '1' : '.45';
                    fillPublishFromPreview(info.publish);
                    fillCommitFromGit(info.git);
                }}).catch(() => {{}});
            }}
            document.getElementById('manageModal').classList.add('open');
        }}
        
        const EDITORS = {{
            antigravity: {{ id: 'antigravity', label: 'Antigravity IDE', scheme: 'antigravity-ide' }},
            cursor: {{ id: 'cursor', label: 'Cursor', scheme: 'cursor' }},
        }};
        let activeEditor = 'antigravity';
        try {{
            const savedEd = localStorage.getItem('preferredEditor');
            if (savedEd && EDITORS[savedEd]) activeEditor = savedEd;
        }} catch (e) {{}}

        function editorLabel(ed) {{
            return (EDITORS[ed || activeEditor] || EDITORS.antigravity).label;
        }}
        function editorScheme(ed) {{
            return (EDITORS[ed || activeEditor] || EDITORS.antigravity).scheme;
        }}
        function setEditor(ed, opts) {{
            if (!EDITORS[ed]) return;
            activeEditor = ed;
            try {{ localStorage.setItem('preferredEditor', ed); }} catch (e) {{}}
            document.querySelectorAll('.editor-btn').forEach(b =>
                b.classList.toggle('active', b.getAttribute('data-editor') === ed));
            const label = editorLabel(ed);
            document.querySelectorAll('.open-btn').forEach(b => {{
                b.textContent = 'Open in ' + label;
            }});
            document.querySelectorAll('.active-editor-name').forEach(el => {{
                el.textContent = label;
            }});
            const np = document.getElementById('newProjBtn');
            if (np) np.title = 'Create a new folder in ~ and open it in ' + label;
            if (!opts || !opts.silent) {{
                showNotification('Default IDE: ' + label, 'info');
            }}
        }}

        function mgOpenEditor(ed) {{
            if (!mgPath) return;
            const target = ed || activeEditor;
            const label = editorLabel(target);
            if (isLocalServer) {{
                fetch('/open-in-editor?path=' + encodeURIComponent(mgPath) + '&editor=' + encodeURIComponent(target) + '&new=true')
                    .then(r => r.json().then(d => ({{ok: r.ok, d}})).catch(() => ({{ok: r.ok, d: {{}}}})))
                    .then(({{ok, d}}) => ok
                        ? showNotification('Opening in ' + label, 'success')
                        : showNotification(d.message || ('Error opening ' + label), 'error'))
                    .catch(() => showNotification('Server error', 'error'));
            }} else {{
                const link = document.createElement('a');
                link.href = editorScheme(target) + '://file/' + mgPath;
                link.click();
                showNotification('Opening in ' + label, 'success');
            }}
        }}
        function mgOpenCursor() {{ mgOpenEditor('cursor'); }}
        function mgOpenReadme() {{ mgOpenFile('README.md'); }}
        function mgOpenFile(f) {{
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            fetch('/open-file?path=' + encodeURIComponent(mgPath) + '&file=' + encodeURIComponent(f) + '&editor=' + encodeURIComponent(activeEditor))
                .then(r => r.json())
                .then(d => showNotification(d.status === 'ok' ? ('Opened ' + f + ' in ' + editorLabel()) : (d.message || 'Not found'),
                                            d.status === 'ok' ? 'success' : 'error'))
                .catch(() => showNotification('Error', 'error'));
        }}
        function mgRun() {{ if (mgPath) launchApp(mgPath, new Event('x')); }}
        function mgBuildImagePrompt(forceRefresh) {{
            const panel = document.getElementById('mgPromptPanel');
            const box = document.getElementById('mgImagePrompt');
            if (!panel || !box) return;
            const title = (document.getElementById('mgF_title')?.value || (mgPath ? mgPath.split('/').pop() : 'Project')).trim();
            const oneLiner = (document.getElementById('mgF_oneLiner')?.value || '').trim();
            const desc = (document.getElementById('mgF_description')?.value || '').trim();
            const cats = (document.getElementById('mgF_categories')?.value || '').trim();
            const tags = (document.getElementById('mgF_tags')?.value || '').trim();
            const topics = [cats, tags].filter(Boolean).join(', ');
            const summary = oneLiner || desc || 'a modern developer/research tool';
            if (forceRefresh || !box.value.trim()) {{
                const lines = [
                    'Create a clean, minimal 16:10 hero cover illustration for a software/research project card named "' + title + '".',
                    'Concept: ' + summary + '.',
                ];
                if (desc && desc !== oneLiner) {{
                    lines.push('Context: ' + desc.slice(0, 260) + (desc.length > 260 ? '…' : ''));
                }}
                if (topics) {{
                    lines.push('Themes/keywords: ' + topics + '.');
                }}
                lines.push(
                    'Style: sleek dark charcoal background (#0a0a0b to #151518), subtle cool blue accent (#6ea8fe), crisp geometric/editorial visual metaphor, high contrast, generous negative space, suitable as a small thumbnail card. No tiny text, no watermarks, no UI clutter.'
                );
                box.value = lines.join('\\n');
            }}
            panel.style.display = '';
        }}
        function mgCopyImagePrompt() {{
            const box = document.getElementById('mgImagePrompt');
            if (!box || !box.value.trim()) {{
                mgBuildImagePrompt(true);
            }}
            const text = box ? box.value : '';
            if (navigator.clipboard && navigator.clipboard.writeText) {{
                navigator.clipboard.writeText(text)
                    .then(() => showNotification('Image generation prompt copied', 'success'))
                    .catch(() => {{
                        box.select();
                        document.execCommand('copy');
                        showNotification('Image generation prompt copied', 'success');
                    }});
            }} else if (box) {{
                box.select();
                document.execCommand('copy');
                showNotification('Image generation prompt copied', 'success');
            }}
        }}
        function mgCapture() {{
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            const btn = document.getElementById('mgShotBtn');
            btn.textContent = '📸 Capturing…'; btn.disabled = true;
            fetch('/capture-screenshot?path=' + encodeURIComponent(mgPath)).then(r => r.json()).then(d => {{
                btn.textContent = '📸 Capture small screenshot'; btn.disabled = false;
                if (d.status === 'ok') {{
                    showNotification('Screenshot saved to project', 'success');
                    const img = document.getElementById('mgShotPreview');
                    img.src = '/screenshot-file?path=' + encodeURIComponent(mgPath) + '&t=' + Date.now();
                    img.style.display = '';
                    markProjectActionDone({{ path: mgPath, acts: ['screenshot'], tip: 'screenshot.png already present', shotDone: true }});
                    regenerateCards();
                }} else showNotification(d.message || 'Capture failed', 'error');
            }}).catch(() => {{ btn.textContent = '📸 Capture small screenshot'; btn.disabled = false; showNotification('Error', 'error'); }});
        }}
        function mgSaveCatalogue() {{
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            const val = id => document.getElementById(id).value.trim();
            const list = s => s ? s.split(',').map(x => x.trim()).filter(Boolean) : [];
            const cat = {{
                id: mgPath.split('/').pop(),
                title: val('mgF_title'),
                oneLiner: val('mgF_oneLiner'),
                description: val('mgF_description'),
                demoUrl: val('mgF_demoUrl'),
                categories: list(val('mgF_categories')),
                tags: list(val('mgF_tags')),
                kind: val('mgF_kind'),
                status: val('mgF_status'),
            }};
            const st = val('mgF_serverType'), sp = val('mgF_serverPort'), sc = val('mgF_serverCommand');
            const auto = document.getElementById('mgF_autoStart').checked;
            if (st || sp || sc || auto) {{
                cat.server = {{ openPath: '/', autoStart: auto }};
                if (st) cat.server.type = st;
                if (sp) cat.server.port = parseInt(sp, 10);
                if (sc) cat.server.command = sc;
            }}
            fetch('/save-catalogue', {{
                method: 'POST', headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ path: mgPath, catalogue: cat }})
            }}).then(r => r.json()).then(d => {{
                document.getElementById('mgSaveHint').textContent = d.status === 'ok' ? 'Saved ✓' : (d.message || 'Error');
                showNotification(d.status === 'ok' ? 'catalogue.json saved' : 'Save failed',
                                 d.status === 'ok' ? 'success' : 'error');
                if (d.status === 'ok') {{
                    markProjectActionDone({{ path: mgPath, acts: ['catalogue'], tip: 'catalogue.json already present', catDone: true }});
                    regenerateCards();
                }}
            }}).catch(() => showNotification('Error', 'error'));
        }}
        
        /* ---- Ports overview ---- */
        function openPorts() {{
            if (!isLocalServer) {{ showNotification('Run server.py for the Ports overview', 'info'); return; }}
            document.getElementById('portsModal').classList.add('open');
            loadPorts();
        }}
        function closePorts() {{ document.getElementById('portsModal').classList.remove('open'); }}
        
        let portsData = [];
        function loadPorts() {{
            const wrap = document.getElementById('portsTableWrap');
            wrap.innerHTML = '<div class="modal-hint">Loading…</div>';
            fetch('/ports').then(r => r.json()).then(d => renderPorts(d.ports || [])).catch(() => {{
                wrap.innerHTML = '<div class="modal-hint">Failed to load ports.</div>';
            }});
        }}
        
        function renderPorts(ports) {{
            portsData = ports;
            const wrap = document.getElementById('portsTableWrap');
            const conflicts = ports.filter(p => p.conflict).length;
            const listening = ports.filter(p => p.listening).length;
            document.getElementById('portsSummary').textContent =
                ports.length + ' ports · ' + listening + ' listening · ' + conflicts + ' conflict' + (conflicts === 1 ? '' : 's');
            if (!ports.length) {{ wrap.innerHTML = '<div class="modal-hint">No designated ports yet. Add a server port via Manage → catalogue.json.</div>'; return; }}
            let rows = '';
            ports.forEach(p => {{
                const projs = p.projects.map(pr =>
                    '<div class="p-proj">' + (pr.title || '') +
                    (pr.designated ? '' : ' <span class="muted">(auto)</span>') + '</div>').join('');
                const state = p.listening
                    ? '<span class="p-state listening">listening</span>'
                    : '<span class="p-state free">free</span>';
                const conflict = p.conflict ? '<span class="p-conflict">⚠ conflict</span>' : '';
                let action = '';
                if (p.listening && p.managed_path) {{
                    action = '<button class="p-stop" onclick="stopPortByNum(' + p.port + ')">Stop</button>';
                }} else if (p.listening) {{
                    action = '<span class="modal-hint">external</span>';
                }}
                rows += '<tr class="ports-row' + (p.conflict ? ' is-conflict' : '') + '">' +
                    '<td class="p-num">:' + p.port + '</td>' +
                    '<td class="p-proj">' + projs + ' ' + conflict + '</td>' +
                    '<td>' + state + '</td>' +
                    '<td>' + action + '</td></tr>';
            }});
            wrap.innerHTML = '<table class="ports-table"><thead><tr><th>Port</th><th>Project(s)</th><th>Status</th><th></th></tr></thead><tbody>' + rows + '</tbody></table>';
            document.getElementById('portsBtn').classList.toggle('has-conflict', conflicts > 0);
            markRunningPorts(ports);
        }}
        
        function stopPortByNum(port) {{
            const entry = portsData.find(p => p.port === port);
            if (!entry || !entry.managed_path) return;
            fetch('/stop-app?path=' + encodeURIComponent(entry.managed_path)).then(r => r.json()).then(() => {{
                showNotification('Stopped server on :' + port, 'success');
                setTimeout(loadPorts, 400);
            }}).catch(() => showNotification('Error', 'error'));
        }}
        
        function markRunningPorts(ports) {{
            const live = new Set((ports || []).filter(p => p.listening).map(p => String(p.port)));
            document.querySelectorAll('.port-pill[data-port]').forEach(el => {{
                el.classList.toggle('running', live.has(el.getAttribute('data-port')));
            }});
        }}
        
        function refreshPortStates() {{
            if (!isLocalServer) return;
            fetch('/ports').then(r => r.json()).then(d => {{
                markRunningPorts(d.ports || []);
                const conflicts = (d.ports || []).filter(p => p.conflict).length;
                const btn = document.getElementById('portsBtn');
                if (btn) btn.classList.toggle('has-conflict', conflicts > 0);
            }}).catch(() => {{}});
        }}
        
        function mgSuggestPort() {{
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            fetch('/suggest-port').then(r => r.json()).then(d => {{
                if (d.port) {{ setVal('mgF_serverPort', d.port); showNotification('Suggested free port ' + d.port, 'success'); }}
            }}).catch(() => showNotification('Error', 'error'));
        }}
        
        function fillCatalogueForm(c) {{
            if (!c) return;
            setVal('mgF_title', c.title || '');
            setVal('mgF_oneLiner', c.oneLiner || '');
            setVal('mgF_description', c.description || '');
            setVal('mgF_demoUrl', c.demoUrl || '');
            setVal('mgF_categories', (c.categories || []).join(', '));
            setVal('mgF_tags', (c.tags || []).join(', '));
            setVal('mgF_kind', c.kind || 'project');
            setVal('mgF_status', c.status || 'active');
            const srv = c.server || {{}};
            setVal('mgF_serverType', srv.type || '');
            setVal('mgF_serverPort', srv.port || '');
            setVal('mgF_serverCommand', srv.command || '');
            document.getElementById('mgF_autoStart').checked = !!srv.autoStart;
        }}
        
        function mgAutogen() {{
            if (!isLocalServer || !mgPath) {{ showNotification('Run server.py for this', 'info'); return; }}
            fetch('/autogen-catalogue?path=' + encodeURIComponent(mgPath)).then(r => r.json()).then(d => {{
                if (d.status === 'ok') {{
                    fillCatalogueForm(d.catalogue);
                    document.getElementById('mgSaveHint').textContent = 'Auto-filled & saved ✓';
                    showNotification('catalogue.json auto-generated', 'success');
                    markProjectActionDone({{ path: mgPath, acts: ['catalogue'], tip: 'catalogue.json already present', catDone: true }});
                    regenerateCards();
                }} else showNotification(d.message || 'Failed', 'error');
            }}).catch(() => showNotification('Error', 'error'));
        }}
        
        function mgGenerateAll() {{
            if (!isLocalServer || !mgPath) {{ showNotification('Run server.py for this', 'info'); return; }}
            const btn = document.getElementById('mgGenAllBtn');
            btn.disabled = true; btn.textContent = '✨ Generating…';
            fetch('/autogen-catalogue?path=' + encodeURIComponent(mgPath)).then(r => r.json()).then(d => {{
                if (d.status === 'ok') fillCatalogueForm(d.catalogue);
                showNotification('catalogue.json created — capturing screenshot…', 'success');
                return fetch('/capture-screenshot?path=' + encodeURIComponent(mgPath));
            }}).then(r => r ? r.json() : null).then(d => {{
                btn.disabled = false; btn.textContent = '✨ Auto-generate catalogue + screenshot';
                if (d && d.status === 'ok') {{
                    showNotification('Done — catalogue + screenshot generated', 'success');
                    const img = document.getElementById('mgShotPreview');
                    img.src = '/screenshot-file?path=' + encodeURIComponent(mgPath) + '&t=' + Date.now();
                    img.style.display = '';
                    markProjectActionDone({{ path: mgPath, acts: ['both', 'catalogue', 'screenshot'], tip: 'Already generated', catDone: true, shotDone: true }});
                    regenerateCards();
                }} else if (d) {{
                    markProjectActionDone({{ path: mgPath, acts: ['catalogue'], tip: 'catalogue.json already present', catDone: true }});
                    showNotification('Catalogue saved; screenshot skipped: ' + (d.message || ''), 'info');
                }}
            }}).catch(() => {{
                btn.disabled = false; btn.textContent = '✨ Auto-generate catalogue + screenshot';
                showNotification('Error', 'error');
            }});
        }}

        let mgPubDefaults = null;

        function bindPublishFormWatchers() {{
            if (window._mgPubBound) return;
            window._mgPubBound = true;
            const nameEl = document.getElementById('mgRepoName');
            if (nameEl) nameEl.addEventListener('input', updatePublishButtons);
            document.querySelectorAll('input[name="mgVis"]').forEach(r => r.addEventListener('change', updatePublishButtons));
            const pages = document.getElementById('mgPages');
            if (pages) pages.addEventListener('change', updatePublishButtons);
        }}

        function publishFormMatchesDefaults() {{
            if (!mgPubDefaults) return true;
            const cur = currentPublishChoices(false);
            const recName = (mgPubDefaults.repo_name || '').trim();
            return cur.visibility === (mgPubDefaults.visibility || 'private')
                && !!cur.pages === !!mgPubDefaults.pages
                && (cur.repo_name || '') === recName;
        }}

        function updatePublishButtons() {{
            const creating = !(mgPubDefaults && mgPubDefaults.has_remote);
            const custom = document.getElementById('mgPublishCustomBtn');
            const defBtn = document.getElementById('mgPublishBtn');
            if (custom) {{
                custom.textContent = creating
                    ? '✨ Create repo with these settings'
                    : '✨ Update repo with these settings';
            }}
            if (defBtn) {{
                defBtn.textContent = creating
                    ? '🚀 Create repo with defaults'
                    : '🚀 Update with defaults';
            }}
        }}

        function fillPublishFromPreview(pub) {{
            const status = document.getElementById('mgPubStatus');
            const custom = document.getElementById('mgPublishCustomBtn');
            const defBtn = document.getElementById('mgPublishBtn');
            const log = document.getElementById('mgPubLog');
            if (log) {{ log.style.display = 'none'; log.innerHTML = ''; }}
            bindPublishFormWatchers();
            if (!pub || pub.status !== 'ok') {{
                if (status) status.textContent = (pub && pub.message) || 'Could not load publish defaults.';
                return;
            }}
            mgPubDefaults = pub.defaults || {{}};
            applyPublishDefaults(mgPubDefaults);
            const ghOk = pub.gh && pub.gh.ok;
            if (custom) custom.disabled = !ghOk;
            if (defBtn) defBtn.disabled = !ghOk;
            updatePublishButtons();
            if (status) {{
                const kind = (mgPubDefaults.kind || {{}});
                const kindNote = kind.backend
                    ? ('Detected ' + (kind.backend_type || 'backend') + ' — Pages off by default.')
                    : (kind.static ? 'Detected static site — public + Pages recommended.' : 'Could not detect site type.');
                const ghNote = ghOk ? '' : (' ' + ((pub.gh && pub.gh.message) || 'gh not ready.'));
                status.textContent = (pub.summary || '') + '. ' + kindNote + ghNote;
            }}
        }}

        function applyPublishDefaults(d) {{
            if (!d) return;
            const vis = d.visibility === 'public' ? 'public' : 'private';
            document.querySelectorAll('input[name="mgVis"]').forEach(r => {{ r.checked = r.value === vis; }});
            const pages = document.getElementById('mgPages');
            if (pages) pages.checked = !!d.pages;
            const nameEl = document.getElementById('mgRepoName');
            const hint = document.getElementById('mgRepoNameHint');
            if (nameEl) {{
                nameEl.value = d.repo_name || d.folder_name || '';
                nameEl.disabled = !!d.has_remote;
            }}
            if (hint) {{
                hint.textContent = d.has_remote
                    ? 'Already on GitHub — name is fixed to the existing remote. Visibility and Pages can still change.'
                    : 'GitHub repository name (not the catalogue title). Local folder stays the same.';
            }}
        }}

        function mgFillPublishDefaults() {{
            if (mgPubDefaults) applyPublishDefaults(mgPubDefaults);
            else if (mgPath) {{
                fetch('/publish-preview?path=' + encodeURIComponent(mgPath))
                    .then(r => r.json()).then(fillPublishFromPreview);
            }}
        }}

        function renderPublishLog(steps) {{
            const log = document.getElementById('mgPubLog');
            if (!log) return;
            log.innerHTML = '';
            (steps || []).forEach(s => {{
                const li = document.createElement('li');
                const cls = s.status === 'ok' ? 'ok' : (s.status === 'error' ? 'err' : 'skip');
                li.className = cls;
                li.textContent = s.name + ': ' + (s.detail || s.status);
                log.appendChild(li);
            }});
            log.style.display = steps && steps.length ? '' : 'none';
        }}

        function currentPublishChoices(useRecommended) {{
            if (useRecommended && mgPubDefaults) {{
                return {{
                    visibility: mgPubDefaults.visibility || 'private',
                    pages: !!mgPubDefaults.pages,
                    repo_name: mgPubDefaults.repo_name || '',
                    defaults: true,
                }};
            }}
            const nameEl = document.getElementById('mgRepoName');
            const typed = nameEl ? (nameEl.value || '').trim() : '';
            const visEl = document.querySelector('input[name="mgVis"]:checked');
            return {{
                visibility: (visEl && visEl.value) || 'private',
                pages: !!(document.getElementById('mgPages') && document.getElementById('mgPages').checked),
                repo_name: typed || (mgPubDefaults && mgPubDefaults.repo_name) || '',
                defaults: false,
            }};
        }}

        function runPublish(path, choices, btn) {{
            const label = btn ? btn.textContent : '';
            if (btn) {{ btn.disabled = true; btn.textContent = '🐙 Publishing…'; }}
            showNotification('Publishing ' + path.split('/').pop() + '…', 'info');
            return fetch('/publish-repo', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify(Object.assign({{ path: path }}, choices)),
            }}).then(r => r.json()).then(d => {{
                if (btn) {{ btn.disabled = false; btn.textContent = label; }}
                updatePublishButtons();
                renderPublishLog(d.steps || []);
                if (d.status === 'ok') {{
                    showNotification(d.message || 'Published', 'success');
                    markProjectActionDone({{
                        path: path,
                        acts: ['publish'],
                        tip: 'Already on GitHub',
                        publishDone: true,
                        visibility: choices && choices.visibility,
                    }});
                    fetch('/project-info?path=' + encodeURIComponent(path)).then(r => r.json()).then(info => {{
                        fillCatalogueForm(info.catalogue || {{}});
                        fillPublishFromPreview(info.publish);
                        if (info.publish && info.publish.defaults && info.publish.defaults.has_screenshot) {{
                            const img = document.getElementById('mgShotPreview');
                            if (img) {{
                                img.src = '/screenshot-file?path=' + encodeURIComponent(path) + '&t=' + Date.now();
                                img.style.display = '';
                            }}
                        }}
                    }}).catch(() => {{}});
                    regenerateCards();
                }} else {{
                    showNotification(d.message || 'Publish failed', 'error');
                }}
                return d;
            }}).catch(() => {{
                if (btn) {{ btn.disabled = false; btn.textContent = label; }}
                updatePublishButtons();
                showNotification('Publish error', 'error');
            }});
        }}

        function mgPublish(useRecommended) {{
            if (!isLocalServer || !mgPath) {{ showNotification('Run server.py for this', 'info'); return; }}
            const choices = currentPublishChoices(!!useRecommended);
            const name = choices.repo_name || mgPath.split('/').pop();
            const pagesNote = choices.pages ? ' with GitHub Pages' : '';
            const creating = !(mgPubDefaults && mgPubDefaults.has_remote);
            const verb = creating ? 'Create' : 'Update';
            const how = useRecommended ? 'recommended defaults' : 'these settings';
            if (!confirm(verb + ' GitHub repo “' + name + '” as ' + choices.visibility + pagesNote + ' using ' + how + '?')) return;
            const btn = document.getElementById(useRecommended ? 'mgPublishBtn' : 'mgPublishCustomBtn');
            runPublish(mgPath, Object.assign(choices, {{ defaults: !!useRecommended }}), btn);
        }}

        function publishNow(path, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            const btn = getEventButton(event);
            setBtnBusy(btn, true);
            fetch('/publish-preview?path=' + encodeURIComponent(path)).then(r => r.json()).then(pub => {{
                if (!pub || pub.status !== 'ok') {{
                    setBtnBusy(btn, false);
                    showNotification((pub && pub.message) || 'Cannot publish this folder', 'error');
                    return;
                }}
                if (pub.gh && !pub.gh.ok) {{
                    setBtnBusy(btn, false);
                    showNotification(pub.gh.message || 'gh not ready', 'error');
                    return;
                }}
                const d = pub.defaults || {{}};
                const vis = d.visibility || 'private';
                const repo = d.repo_name || path.split('/').pop();
                const pagesNote = d.pages ? ' with GitHub Pages' : '';
                if (!confirm('Publish GitHub repo “' + repo + '” as ' + vis + pagesNote + ' using recommended defaults?')) {{
                    setBtnBusy(btn, false);
                    return;
                }}
                runPublish(path, {{ visibility: vis, pages: !!d.pages, repo_name: repo, defaults: true }}, null)
                    .then(res => {{
                        if (!res || res.status !== 'ok') setBtnBusy(btn, false);
                    }});
            }}).catch(() => {{ setBtnBusy(btn, false); showNotification('Error', 'error'); }});
        }}

        let mgGitTree = null;

        function fillCommitFromGit(git) {{
            const section = document.getElementById('mgCommitSection');
            const status = document.getElementById('mgCommitStatus');
            const btn = document.getElementById('mgCommitBtn');
            const log = document.getElementById('mgCommitLog');
            if (log) {{ log.style.display = 'none'; log.innerHTML = ''; }}
            if (!git || git.status !== 'ok' || !git.is_repo) {{
                if (section) section.style.display = 'none';
                mgGitTree = null;
                return;
            }}
            mgGitTree = git;
            if (section) section.style.display = '';
            const bits = [];
            if (git.branch) bits.push('⎇ ' + git.branch);
            if (git.changed_count) bits.push(git.changed_count + ' changed');
            if (git.untracked_count) bits.push(git.untracked_count + ' untracked');
            if (git.ahead) bits.push('↑' + git.ahead);
            if (git.behind) bits.push('↓' + git.behind);
            if (!git.dirty && !git.ahead) bits.push('clean');
            if (status) status.textContent = bits.join(' · ') + (git.has_remote ? '' : ' · no origin (commit only)');
            const msg = document.getElementById('mgCommitMsg');
            if (msg) msg.value = git.suggested_message || 'Update project';
            const pushEl = document.getElementById('mgDoPush');
            if (pushEl) pushEl.checked = !!git.has_remote;
            renderCommitFiles(git);
            const inc = document.getElementById('mgIncUntracked');
            if (inc && !inc._bound) {{
                inc._bound = true;
                inc.addEventListener('change', () => {{ if (mgGitTree) renderCommitFiles(mgGitTree); }});
            }}
            if (btn) {{
                if (git.dirty) btn.textContent = '⬆ Commit & push';
                else if (git.ahead) btn.textContent = '⬆ Push ' + git.ahead + ' commit' + (git.ahead === 1 ? '' : 's');
                else btn.textContent = '⬆ Nothing to commit';
                btn.disabled = !git.dirty && !git.ahead;
            }}
        }}

        function renderCommitFiles(git) {{
            const wrap = document.getElementById('mgCommitFiles');
            if (!wrap) return;
            wrap.innerHTML = '';
            const includeUntracked = !!(document.getElementById('mgIncUntracked') && document.getElementById('mgIncUntracked').checked);
            (git.files || []).forEach(f => {{
                if (f.kind === 'untracked' && !includeUntracked) return;
                const row = document.createElement('label');
                row.className = 'commit-file';
                const cb = document.createElement('input');
                cb.type = 'checkbox';
                cb.checked = f.kind !== 'unmerged';
                cb.dataset.path = f.path;
                cb.dataset.kind = f.kind;
                cb.addEventListener('change', () => {{
                    if (!cb.checked && isLocalServer && mgPath) {{
                        if (confirm('Add “' + f.path + '” to .gitignore?')) {{
                            addToGitignore(mgPath, f.path);
                        }}
                    }}
                }});
                const xy = document.createElement('span');
                xy.className = 'commit-xy' + (f.kind === 'untracked' ? ' untracked' : '');
                xy.textContent = f.xy || (f.kind === 'untracked' ? '??' : 'M');
                const name = document.createElement('span');
                name.textContent = f.path;
                row.appendChild(cb);
                row.appendChild(xy);
                row.appendChild(name);
                wrap.appendChild(row);
            }});
            if (!wrap.children.length) {{
                wrap.innerHTML = '<div class="modal-hint">No matching files.</div>';
            }}
        }}

        function mgToggleCommitOpts() {{
            const el = document.getElementById('mgCommitOpts');
            if (el) el.style.display = el.style.display === 'none' ? '' : 'none';
        }}

        function mgCommitSelect(on) {{
            document.querySelectorAll('#mgCommitFiles input[type=checkbox]').forEach(cb => {{ cb.checked = !!on; }});
        }}

        function addToGitignore(path, relFile) {{
            if (!isLocalServer || !path || !relFile) return;
            fetch('/git-ignore-file', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ path: path, file: relFile }}),
            }}).then(r => r.json()).then(d => {{
                if (d.status === 'ok') {{
                    showNotification((d.added ? 'Added to .gitignore: ' : 'Already in .gitignore: ') + relFile, 'success');
                    fetch('/git-status?path=' + encodeURIComponent(path)).then(r => r.json()).then(git => {{
                        if (git && git.status === 'ok') fillCommitFromGit(git);
                    }}).catch(() => {{}});
                }} else showNotification(d.message || 'Failed to update .gitignore', 'error');
            }}).catch(() => showNotification('Error updating .gitignore', 'error'));
        }}

        function selectedCommitFiles() {{
            const includeUntracked = !!(document.getElementById('mgIncUntracked') && document.getElementById('mgIncUntracked').checked);
            const boxes = document.querySelectorAll('#mgCommitFiles input[type=checkbox]');
            if (!boxes.length) return null;
            const files = [];
            boxes.forEach(cb => {{
                if (!cb.checked) return;
                if (cb.dataset.kind === 'untracked' && !includeUntracked) return;
                if (cb.dataset.path) files.push(cb.dataset.path);
            }});
            return files;
        }}

        function runCommitPush(path, payload, btn) {{
            const label = btn ? btn.textContent : '';
            if (btn) {{ btn.disabled = true; btn.textContent = '⬆ Working…'; }}
            return fetch('/git-commit-push', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify(Object.assign({{ path: path }}, payload)),
            }}).then(r => r.json()).then(d => {{
                if (btn) {{ btn.disabled = false; btn.textContent = label; }}
                const log = document.getElementById('mgCommitLog');
                if (log) {{
                    log.innerHTML = '';
                    (d.steps || []).forEach(s => {{
                        const li = document.createElement('li');
                        li.className = s.status === 'ok' ? 'ok' : (s.status === 'error' ? 'err' : 'skip');
                        li.textContent = s.name + ': ' + (s.detail || s.status);
                        log.appendChild(li);
                    }});
                    log.style.display = (d.steps && d.steps.length) ? '' : 'none';
                }}
                if (d.status === 'ok') {{
                    showNotification(d.message || 'Committed', 'success');
                    if (d.tree) fillCommitFromGit(d.tree);
                    const isClean = !d.tree || !d.tree.dirty;
                    if (isClean) {{
                        markProjectActionDone({{
                            path: path,
                            acts: ['commit'],
                            tip: 'No uncommitted changes',
                            commitDone: true,
                            pushed: !!(payload && payload.push),
                        }});
                    }}
                    regenerateCards();
                }} else showNotification(d.message || 'Commit failed', 'error');
                return d;
            }}).catch(() => {{
                if (btn) {{ btn.disabled = false; btn.textContent = label; }}
                showNotification('Commit error', 'error');
            }});
        }}

        function mgCommitPush() {{
            if (!isLocalServer || !mgPath) {{ showNotification('Run server.py for this', 'info'); return; }}
            const files = selectedCommitFiles();
            const msgEl = document.getElementById('mgCommitMsg');
            const message = msgEl ? msgEl.value.trim() : '';
            const include = !!(document.getElementById('mgIncUntracked') && document.getElementById('mgIncUntracked').checked);
            const doPush = !!(document.getElementById('mgDoPush') && document.getElementById('mgDoPush').checked);
            const n = files ? files.length : ((mgGitTree && mgGitTree.default_files) || []).length;
            const pushNote = doPush ? ' and push' : '';
            if (!confirm('Commit ' + n + ' file(s)' + pushNote + (message ? (' as “' + message + '”') : '') + '?')) return;
            runCommitPush(mgPath, {{
                message: message,
                files: files,
                include_untracked: include,
                push: doPush,
            }}, document.getElementById('mgCommitBtn'));
        }}

        function commitNow(path, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            const btn = getEventButton(event);
            setBtnBusy(btn, true);
            fetch('/git-status?path=' + encodeURIComponent(path)).then(r => r.json()).then(git => {{
                if (!git || git.status !== 'ok') {{
                    setBtnBusy(btn, false);
                    showNotification((git && git.message) || 'Not a git repo', 'error');
                    return;
                }}
                const n = (git.default_files || []).length;
                const msg = git.suggested_message || 'Update project';
                const pushNote = git.has_remote ? ' and push' : ' (no remote — commit only)';
                if (!confirm('Commit ' + n + ' file(s)' + pushNote + ' as “' + msg + '”?')) {{
                    setBtnBusy(btn, false);
                    return;
                }}
                runCommitPush(path, {{
                    message: msg,
                    include_untracked: true,
                    push: !!git.has_remote,
                }}, null).then(res => {{
                    if (!res || res.status !== 'ok') setBtnBusy(btn, false);
                }});
            }}).catch(() => {{ setBtnBusy(btn, false); showNotification('Error', 'error'); }});
        }}

        /* ---- Early-press UX feedback for async action buttons ----
           When a button's post-refresh effect is to become disabled/completed
           (e.g. catalogue, screenshot, commit, publish, clone), simulate that
           pressed/disabled state immediately upon completion so the user gets
           clear, instant visual confirmation before any background rebuild. */
        function getEventButton(event) {{
            if (!event) return null;
            if (event.currentTarget && event.currentTarget.tagName === 'BUTTON') return event.currentTarget;
            return event.target && event.target.closest ? event.target.closest('button') : null;
        }}
        function setBtnBusy(btn, busy) {{
            if (!btn) return;
            btn.classList.toggle('is-busy', !!busy);
            if (busy) {{
                btn.setAttribute('aria-busy', 'true');
            }} else {{
                btn.removeAttribute('aria-busy');
            }}
        }}
        function markBtnCompleted(btn, tip) {{
            if (!btn) return;
            btn.classList.remove('is-busy');
            btn.removeAttribute('aria-busy');
            btn.classList.add('is-disabled', 'just-done');
            btn.disabled = true;
            btn.setAttribute('aria-disabled', 'true');
            if (tip) btn.title = tip;
            btn.onclick = function(e) {{ if (e) e.stopPropagation(); }};
        }}
        function findProjectContainers(opts) {{
            const matches = [];
            const path = opts && opts.path;
            const repoName = opts && opts.repoName;
            document.querySelectorAll('.table-row, .project-card, .feed-card').forEach(el => {{
                if (path && el.getAttribute('data-path') === path) matches.push(el);
                else if (repoName && el.getAttribute('data-repo-name') === repoName) matches.push(el);
            }});
            return matches;
        }}
        function markProjectActionDone(opts) {{
            if (!opts) return;
            const acts = Array.isArray(opts.acts) ? opts.acts : [];
            const containers = findProjectContainers(opts);
            containers.forEach(el => {{
                acts.forEach(act => {{
                    el.querySelectorAll('button[data-act="' + act + '"]').forEach(btn => {{
                        markBtnCompleted(btn, opts.tip);
                    }});
                }});
                if (el.classList.contains('table-row')) {{
                    if (opts.catDone) {{
                        const td = el.querySelector('.col-cat');
                        if (td) {{
                            td.setAttribute('data-sort', '1');
                            td.innerHTML = '<span class="has-yes" title="catalogue.json present">✓</span>';
                        }}
                    }}
                    if (opts.shotDone) {{
                        const td = el.querySelector('.col-shot');
                        if (td) {{
                            td.setAttribute('data-sort', '1');
                            td.innerHTML = '<span class="has-yes" title="screenshot.png present">✓</span>';
                        }}
                    }}
                    if (opts.commitDone) {{
                        const dirtyTd = el.querySelector('.col-dirty');
                        if (dirtyTd) {{
                            dirtyTd.setAttribute('data-sort', '0');
                            dirtyTd.textContent = '✓';
                        }}
                        if (opts.pushed) {{
                            const syncTd = el.querySelector('.col-sync');
                            if (syncTd) {{
                                syncTd.setAttribute('data-sort', '0');
                                syncTd.textContent = '✓';
                            }}
                        }}
                    }}
                    if (opts.publishDone && opts.visibility) {{
                        const remTd = el.querySelector('.col-remote');
                        if (remTd) {{
                            const isPub = opts.visibility === 'public';
                            remTd.setAttribute('data-sort', isPub ? '3' : '2');
                            remTd.textContent = isPub ? '🌐 public' : '🔒 private';
                        }}
                    }}
                }}
            }});
        }}
        
        /* Cards are baked into dashboard.html at generation time, so a plain
           reload re-fetches stale HTML. Ask the server to rebuild dashboard.html
           first (re-baking cards from the new catalogue.json / screenshot.png),
           then reload so the refreshed card shows immediately. */
        function reloadWithFreshCards(delay) {{
            const go = () => location.reload();
            if (!isLocalServer) {{ setTimeout(go, delay || 0); return; }}
            fetch('/regenerate-dashboard').then(r => r.json()).then(go).catch(go);
        }}

        /* Fire-and-forget rebuild of dashboard.html (no reload). Used by the
           Manage modal, which updates its own preview live but should still
           keep the baked cards in sync for the next load. */
        function regenerateCards() {{
            if (isLocalServer) fetch('/regenerate-dashboard').catch(() => {{}});
        }}

        /* Inline table generate buttons */
        function autogenCatalogue(path, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            const btn = getEventButton(event);
            setBtnBusy(btn, true);
            fetch('/autogen-catalogue?path=' + encodeURIComponent(path)).then(r => r.json()).then(d => {{
                if (d.status === 'ok') {{
                    markBtnCompleted(btn, 'catalogue.json already present');
                    markProjectActionDone({{ path: path, acts: ['catalogue'], tip: 'catalogue.json already present', catDone: true }});
                    showNotification('catalogue.json created for ' + path.split('/').pop(), 'success');
                    reloadWithFreshCards();
                }} else {{
                    setBtnBusy(btn, false);
                    showNotification(d.message || 'Failed', 'error');
                }}
            }}).catch(() => {{ setBtnBusy(btn, false); showNotification('Error', 'error'); }});
        }}
        
        function autogenScreenshot(path, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            const btn = getEventButton(event);
            setBtnBusy(btn, true);
            showNotification('Capturing screenshot for ' + path.split('/').pop() + '…', 'info');
            fetch('/capture-screenshot?path=' + encodeURIComponent(path)).then(r => r.json()).then(d => {{
                if (d.status === 'ok') {{
                    markBtnCompleted(btn, 'screenshot.png already present');
                    markProjectActionDone({{ path: path, acts: ['screenshot'], tip: 'screenshot.png already present', shotDone: true }});
                    showNotification('Screenshot saved', 'success');
                    reloadWithFreshCards();
                }} else {{
                    setBtnBusy(btn, false);
                    showNotification(d.message || 'Failed', 'error');
                }}
            }}).catch(() => {{ setBtnBusy(btn, false); showNotification('Error', 'error'); }});
        }}

        function promptImageGenerator(path, title, description, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            const btn = getEventButton(event);
            const name = title || path.split('/').pop();
            const descPart = description ? ' — ' + description : '';
            const defaultPrompt =
                'Clean, minimalist flat vector icon and preview graphic for the project "' +
                name + '"' + descPart +
                '. Modern geometric aesthetic, crisp edges, subtle gradient background, no text, suitable as a 16:9 screenshot.png thumbnail.';
            const finalPrompt = window.prompt('Describe the image to generate for ' + name + ':', defaultPrompt);
            if (!finalPrompt || !finalPrompt.trim()) return;
            setBtnBusy(btn, true);
            showNotification('Generating screenshot.png for ' + name + '…', 'info');
            fetch('/generate-image-screenshot', {{
                method: 'POST',
                headers: {{ 'Content-Type': 'application/json' }},
                body: JSON.stringify({{ path: path, prompt: finalPrompt.trim() }}),
            }}).then(r => r.json()).then(d => {{
                if (d.status === 'ok') {{
                    markBtnCompleted(btn, 'screenshot.png already present');
                    markProjectActionDone({{ path: path, acts: ['screenshot'], tip: 'screenshot.png already present', shotDone: true }});
                    showNotification('Generated screenshot.png for ' + name, 'success');
                    reloadWithFreshCards();
                }} else {{
                    setBtnBusy(btn, false);
                    showNotification(d.message || 'Image generation failed', 'error');
                }}
            }}).catch(() => {{ setBtnBusy(btn, false); showNotification('Error generating image', 'error'); }});
        }}
        
        function autogenBoth(path, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            const btn = getEventButton(event);
            setBtnBusy(btn, true);
            const name = path.split('/').pop();
            showNotification('Generating catalogue + screenshot for ' + name + '…', 'info');
            fetch('/autogen-catalogue?path=' + encodeURIComponent(path)).then(r => r.json())
                .then(() => fetch('/capture-screenshot?path=' + encodeURIComponent(path)))
                .then(r => r.json()).then(d => {{
                    markBtnCompleted(btn, 'catalogue.json and screenshot.png present');
                    markProjectActionDone({{ path: path, acts: ['both', 'catalogue', 'screenshot'], tip: 'Already generated', catDone: true, shotDone: true }});
                    showNotification('Generated catalogue + screenshot for ' + name, 'success');
                    reloadWithFreshCards();
                }}).catch(() => {{
                    markBtnCompleted(btn, 'catalogue.json created');
                    markProjectActionDone({{ path: path, acts: ['both', 'catalogue'], tip: 'catalogue.json already present', catDone: true }});
                    showNotification('catalogue.json created (screenshot may have failed)', 'info');
                    reloadWithFreshCards();
                }});
        }}
        
        /* ---- GitHub repos: open / clone ---- */
        function openGithub(url, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            window.open(url, '_blank');
        }}
        
        function cloneRepo(cloneUrl, name, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            if (!isLocalServer) {{ showNotification('Run server.py to clone', 'info'); return; }}
            const btn = getEventButton(event);
            setBtnBusy(btn, true);
            showNotification('Cloning ' + name + ' into ~/' + name + '…', 'info');
            fetch('/clone-repo?url=' + encodeURIComponent(cloneUrl) + '&name=' + encodeURIComponent(name) + '&editor=' + encodeURIComponent(activeEditor))
                .then(r => r.json()).then(d => {{
                    if (d.status === 'ok') {{
                        markBtnCompleted(btn, 'Already cloned locally');
                        markProjectActionDone({{ repoName: name, acts: ['clone', 'setup'], tip: 'Already cloned locally' }});
                    }} else {{
                        setBtnBusy(btn, false);
                    }}
                    showNotification(d.status === 'ok' ? (d.message || 'Cloned') : (d.message || 'Clone failed'),
                                     d.status === 'ok' ? 'success' : 'error');
                }}).catch(() => {{ setBtnBusy(btn, false); showNotification('Error', 'error'); }});
        }}
        
        function cloneRepoSetup(cloneUrl, name, event) {{
            if (event) {{ event.preventDefault(); event.stopPropagation(); }}
            if (!isLocalServer) {{ showNotification('Run server.py to clone', 'info'); return; }}
            const btn = getEventButton(event);
            setBtnBusy(btn, true);
            showNotification('Cloning ' + name + ' + generating catalogue/screenshot… (may take a moment)', 'info');
            fetch('/clone-repo?setup=1&url=' + encodeURIComponent(cloneUrl) + '&name=' + encodeURIComponent(name) + '&editor=' + encodeURIComponent(activeEditor))
                .then(r => r.json()).then(d => {{
                    if (d.status === 'ok') {{
                        markBtnCompleted(btn, 'Already cloned locally');
                        markProjectActionDone({{ repoName: name, acts: ['clone', 'setup'], tip: 'Already cloned locally' }});
                    }} else {{
                        setBtnBusy(btn, false);
                    }}
                    showNotification(d.status === 'ok' ? (d.message || 'Cloned + set up') : (d.message || 'Failed'),
                                     d.status === 'ok' ? 'success' : 'error');
                }}).catch(() => {{ setBtnBusy(btn, false); showNotification('Error', 'error'); }});
        }}
        
        /* ---- New project folder in ~ ---- */
        function newProject() {{
            if (!isLocalServer) {{ showNotification('Run server.py to create projects', 'info'); return; }}
            const name = prompt('New project name (folder created in your home directory ~):');
            if (!name) return;
            const clean = name.trim();
            if (!clean) return;
            showNotification('Creating ~/' + clean + '…', 'info');
            fetch('/new-project?name=' + encodeURIComponent(clean) + '&editor=' + encodeURIComponent(activeEditor)).then(r => r.json()).then(d => {{
                if (d.status === 'ok') {{
                    showNotification(d.message || ('Created ' + d.path + ' — opening in ' + editorLabel()), 'success');
                }} else {{
                    showNotification(d.message || 'Could not create project', 'error');
                }}
            }}).catch(() => showNotification('Error', 'error'));
        }}
        
        /* ---- Refresh GitHub cache ---- */
        function refreshGithub() {{
            if (!isLocalServer) {{ showNotification('Run server.py for this', 'info'); return; }}
            const btn = document.getElementById('ghRefreshBtn');
            if (btn) {{ btn.disabled = true; btn.textContent = '↻ Refreshing…'; }}
            showNotification('Refreshing GitHub repos (this can take a minute)…', 'info');
            fetch('/refresh-github').then(r => r.json()).then(d => {{
                showNotification(d.message || 'GitHub refresh started', d.status === 'ok' ? 'success' : 'error');
                if (btn) {{ btn.disabled = false; btn.textContent = '↻ GitHub'; }}
            }}).catch(() => {{
                if (btn) {{ btn.disabled = false; btn.textContent = '↻ GitHub'; }}
                showNotification('Error', 'error');
            }});
        }}
        
        document.addEventListener('keydown', e => {{ if (e.key === 'Escape') {{ closeManage(); closePorts(); }} }});
        
        let themePref = document.documentElement.getAttribute('data-theme-pref') || 'auto';
        const themeMedia = window.matchMedia ? window.matchMedia('(prefers-color-scheme: light)') : null;

        function resolveTheme(pref) {{
            if (pref === 'light' || pref === 'dark') return pref;
            return (themeMedia && themeMedia.matches) ? 'light' : 'dark';
        }}

        function applyTheme(pref) {{
            themePref = (pref === 'light' || pref === 'dark') ? pref : 'auto';
            const resolved = resolveTheme(themePref);
            document.documentElement.setAttribute('data-theme', resolved);
            document.documentElement.setAttribute('data-theme-pref', themePref);
            const meta = document.querySelector('meta[name="theme-color"]');
            if (meta) meta.setAttribute('content', resolved === 'light' ? '#ffffff' : '#0a0a0b');
            document.querySelectorAll('.theme-btn').forEach(b =>
                b.classList.toggle('active', b.getAttribute('data-theme-pref') === themePref));
            return resolved;
        }}

        function setTheme(pref) {{
            const next = (pref === 'light' || pref === 'dark') ? pref : 'auto';
            try {{ localStorage.setItem('dashboardTheme', next); }} catch (e) {{}}
            const resolved = applyTheme(next);
            const label = next === 'auto' ? ('System (' + resolved + ')') : (next[0].toUpperCase() + next.slice(1) + ' mode');
            showNotification('Theme: ' + label, 'info');
        }}

        if (themeMedia) {{
            const onSystemThemeChange = () => {{ if (themePref === 'auto') applyTheme('auto'); }};
            if (themeMedia.addEventListener) themeMedia.addEventListener('change', onSystemThemeChange);
            else if (themeMedia.addListener) themeMedia.addListener(onSystemThemeChange);
        }}

        (function() {{
            let v = PUBLIC_PAGE ? 'grid' : (HAS_GROUP_ROWS ? 'rows' : 'grid');
            const h = (location.hash || '').replace('#', '');
            if (['rows', 'grid', 'feed', 'table'].includes(h)) {{
                v = h;
            }} else {{
                try {{
                    const saved = localStorage.getItem('dashboardView');
                    if (saved && ['rows', 'grid', 'feed', 'table'].includes(saved)) v = saved;
                    else if (PUBLIC_PAGE) v = 'grid';
                    else if (HAS_GROUP_ROWS) v = 'rows';
                }} catch (e) {{}}
            }}
            switchView(v);
            setEditor(activeEditor, {{ silent: true }});
            applyTheme(themePref);
            applyTableCols();
            applyTableActs();

            // Restore persisted filter chips (location, visibility, group),
            // agent toggles, grid/table sort, action guide, and legend state.
            try {{
                const savedLoc = localStorage.getItem('dashboardLocFilter');
                if (savedLoc) {{
                    const chips = Array.from(document.querySelectorAll('.loc-chips .fchip:not(.stale-toggle)'));
                    const match = chips.find(b => b.getAttribute('data-filter') === savedLoc);
                    if (match) {{
                        locFilter = savedLoc;
                        chips.forEach(b => b.classList.toggle('active', b === match));
                    }}
                }}
                const savedVis = localStorage.getItem('dashboardVisFilter');
                if (savedVis) {{
                    const chips = Array.from(document.querySelectorAll('.vis-chips .fchip'));
                    const match = chips.find(b => b.getAttribute('data-vis') === savedVis);
                    if (match) {{
                        visFilter = savedVis;
                        chips.forEach(b => b.classList.toggle('active', b === match));
                    }}
                }}
                const savedGroup = localStorage.getItem('dashboardGroupFilter');
                if (savedGroup) {{
                    const chips = Array.from(document.querySelectorAll('.group-chips .fchip'));
                    const match = chips.find(b => b.getAttribute('data-group') === savedGroup);
                    if (match) {{
                        groupFilter = savedGroup;
                        chips.forEach(b => b.classList.toggle('active', b === match));
                    }}
                }}
            }} catch (e) {{}}

            const agentsCb = document.getElementById('showAgents');
            if (agentsCb) agentsCb.checked = showAgents;
            const agentsLbl = document.querySelector('.agents-toggle');
            if (agentsLbl) agentsLbl.classList.toggle('active', showAgents);

            const staleCb = document.getElementById('showStaleAgents');
            if (staleCb) staleCb.checked = showStaleAgents;
            const staleLbl = document.querySelector('.stale-toggle:not(.agents-toggle)');
            if (staleLbl) staleLbl.classList.toggle('active', showStaleAgents);

            applyFilters();

            try {{
                const savedGridSort = localStorage.getItem('dashboardGridSort');
                const sortSel = document.getElementById('sortSelect');
                if (savedGridSort && sortSel && Array.from(sortSel.options).some(o => o.value === savedGridSort)) {{
                    sortSel.value = savedGridSort;
                    sortGrid(savedGridSort);
                }}
            }} catch (e) {{}}

            try {{
                const rawSort = localStorage.getItem(TABLE_SORT_STORAGE);
                if (rawSort) {{
                    const parsed = JSON.parse(rawSort);
                    if (parsed && Number.isInteger(parsed.col) && (parsed.dir === 'asc' || parsed.dir === 'desc')) {{
                        sortTable(parsed.col, parsed.type === 'num' ? 'num' : 'text', parsed.dir);
                    }}
                }}
            }} catch (e) {{}}

            try {{
                if (localStorage.getItem('dashboardActGuideOpen') === 'true') {{
                    toggleActGuide(true);
                }}
                if (localStorage.getItem('dashboardLegendOpen') === 'true') {{
                    toggleLegend(true);
                }}
            }} catch (e) {{}}
        }})();

        (function initRowDrag() {{
            const wrap = document.getElementById('groupRows');
            if (!wrap) return;
            let draggingId = null;
            let mark = null;

            function ensureMark() {{
                if (!mark) {{
                    mark = document.createElement('div');
                    mark.className = 'row-placeholder';
                }}
                return mark;
            }}
            function clearMark() {{
                mark && mark.remove();
                mark = null;
                wrap.querySelectorAll('.category-row.row-dragging').forEach(r => r.classList.remove('row-dragging'));
            }}
            function placeMark(clientY) {{
                const rows = [...wrap.querySelectorAll('.category-row:not(.row-dragging):not([data-locked])')];
                let target = null;
                for (const row of rows) {{
                    const r = row.getBoundingClientRect();
                    if (clientY < r.top + r.height / 2) {{
                        target = row;
                        break;
                    }}
                }}
                const el = ensureMark();
                if (target) wrap.insertBefore(el, target);
                else wrap.appendChild(el);
            }}
            function persistOrder() {{
                const ids = [...wrap.querySelectorAll('.category-row')].map(r => r.getAttribute('data-group-id'));
                const byId = {{}};
                (REPO_GROUPS.columns || []).forEach(c => {{ byId[String(c.id)] = c; }});
                const seen = new Set();
                const next = [];
                ids.forEach(id => {{
                    if (byId[id] && !seen.has(id)) {{
                        next.push(byId[id]);
                        seen.add(id);
                    }}
                }});
                (REPO_GROUPS.columns || []).forEach(c => {{
                    const id = String(c.id);
                    if (!seen.has(id)) next.push(c);
                }});
                REPO_GROUPS.columns = next;
                persistRepoGroups('Category order saved');
            }}

            wrap.addEventListener('dragstart', e => {{
                const handle = e.target.closest('.row-handle');
                if (!handle) return;
                const row = handle.closest('.category-row');
                draggingId = row.getAttribute('data-group-id');
                e.dataTransfer.setData('text/plain', draggingId);
                e.dataTransfer.effectAllowed = 'move';
                requestAnimationFrame(() => row.classList.add('row-dragging'));
            }});
            wrap.addEventListener('dragend', () => {{
                draggingId = null;
                clearMark();
            }});
            wrap.addEventListener('dragover', e => {{
                if (!draggingId) return;
                e.preventDefault();
                e.dataTransfer.dropEffect = 'move';
                placeMark(e.clientY);
            }});
            wrap.addEventListener('drop', e => {{
                if (!draggingId) return;
                e.preventDefault();
                const row = wrap.querySelector('.category-row.row-dragging');
                const before = mark && mark.nextElementSibling;
                clearMark();
                if (row) wrap.insertBefore(row, before && before.parentNode === wrap ? before : null);
                draggingId = null;
                persistOrder();
            }});
        }})();
        
        function openProject(path, event, editorOverride) {{
            event.preventDefault();
            event.stopPropagation();
            const ed = editorOverride || activeEditor;
            const label = editorLabel(ed);
            if (isLocalServer) {{
                fetch('/open-in-editor?path=' + encodeURIComponent(path) + '&editor=' + encodeURIComponent(ed) + '&new=true')
                    .then(r => r.json().then(d => ({{ok: r.ok, d}})).catch(() => ({{ok: r.ok, d: {{}}}})))
                    .then(({{ok, d}}) => ok
                        ? showNotification('Opening in ' + label + ': ' + path.split('/').pop(), 'success')
                        : showNotification(d.message || ('Error opening ' + label), 'error'))
                    .catch(() => showNotification('Server error', 'error'));
            }} else {{
                const link = document.createElement('a');
                link.href = editorScheme(ed) + '://file/' + path;
                link.click();
                showNotification('Opening in ' + label + ': ' + path.split('/').pop(), 'success');
            }}
        }}
        
        function launchApp(path, event) {{
            event.preventDefault();
            event.stopPropagation();
            if (!isLocalServer) {{
                showNotification('Run server.py to launch app servers', 'info');
                return;
            }}
            const name = path.split('/').pop();
            // The server starts the dev server and opens Chrome once it's ready.
            showNotification('Starting ' + name + '… opening in Chrome', 'info');
            fetch('/launch-app?path=' + encodeURIComponent(path))
                .then(r => r.json())
                .then(data => {{
                    if (data.url) {{
                        showNotification('Running ' + data.url + ' → Chrome', 'success');
                        setTimeout(refreshPortStates, 1500);
                    }} else {{
                        showNotification(data.reason || 'No server to run', 'error');
                    }}
                }})
                .catch(() => showNotification('Server error', 'error'));
        }}
        
        function openBoth(path, event) {{
            event.preventDefault();
            event.stopPropagation();
            const name = path.split('/').pop();
            const ed = activeEditor;
            const label = editorLabel(ed);
            if (!isLocalServer) {{
                // Fall back to just opening the IDE via its URL scheme.
                const link = document.createElement('a');
                link.href = editorScheme(ed) + '://file/' + path;
                link.click();
                showNotification('Opened in ' + label + ' (run server.py to also launch app)', 'info');
                return;
            }}
            // Always a new window so this launcher workspace stays put.
            showNotification('Opening ' + name + ' in ' + label + ' + app → Chrome', 'info');
            fetch('/open-both?path=' + encodeURIComponent(path) + '&editor=' + encodeURIComponent(ed) + '&new=true')
                .then(r => r.json())
                .then(data => {{
                    if (data.url) {{
                        showNotification(label + ' opened, app running ' + data.url + ' → Chrome', 'success');
                    }} else {{
                        showNotification('Opened in ' + label + ' (no server to run)', 'info');
                    }}
                }})
                .catch(() => showNotification('Server error', 'error'));
        }}
        
        function togglePin(path, event) {{
            event.preventDefault();
            event.stopPropagation();
            if (isLocalServer) {{
                const btn = getEventButton(event);
                setBtnBusy(btn, true);
                fetch('/toggle-pin?path=' + encodeURIComponent(path))
                    .then(r => r.json())
                    .then(data => {{
                        setBtnBusy(btn, false);
                        if (btn) {{
                            btn.classList.toggle('pinned', !!data.pinned);
                            btn.title = (data.pinned ? 'Unpin' : 'Pin') + ' this project';
                        }}
                        showNotification(data.pinned ? 'Pinned!' : 'Unpinned', 'success');
                        setTimeout(() => location.reload(), 400);
                    }})
                    .catch(() => {{ setBtnBusy(btn, false); showNotification('Error', 'error'); }});
            }} else {{
                showNotification('Run server.py to pin projects', 'info');
            }}
        }}
        
        function toggleOsxFolders(show) {{
            document.querySelectorAll('#homeFoldersContent .project-card[data-osx="true"]').forEach(card => {{
                card.classList.toggle('visible', show);
            }});
            localStorage.setItem('showOsxFolders', show);
        }}
        
        // Restore toggle state from localStorage
        (function() {{
            const saved = localStorage.getItem('showOsxFolders') === 'true';
            const cb = document.getElementById('showOsxFolders');
            if (cb) {{
                cb.checked = saved;
                if (saved) toggleOsxFolders(true);
            }}
        }})();
        
        function showNotification(msg, type = 'info') {{
            const n = document.createElement('div');
            n.className = 'notification ' + type;
            n.textContent = msg;
            document.body.appendChild(n);
            setTimeout(() => {{ n.style.opacity = '0'; setTimeout(() => n.remove(), 300); }}, 2000);
        }}
        
        const statusEl = document.getElementById('serverStatus');
        if (isLocalServer) {{
            statusEl.textContent = '🟢 Server';
            statusEl.style.background = 'rgba(76,175,80,0.3)';
        }} else {{
            statusEl.textContent = '🟡 File mode';
            statusEl.style.background = 'rgba(255,193,7,0.3)';
        }}
        
        /* ---- Live servers bar ---- */
        function renderLiveBar(servers) {{
            const bar = document.getElementById('liveBar');
            const items = document.getElementById('liveBarItems');
            if (!servers.length) {{ bar.style.display = 'none'; return; }}
            bar.style.display = 'flex';
            items.textContent = '';
            servers.forEach(s => {{
                const name = (s.path || '').split('/').pop();
                const chip = document.createElement('div');
                chip.className = 'live-server-chip';
                const label = document.createElement('span');
                label.textContent = name + ' ';
                const type = document.createElement('span');
                type.style.cssText = 'color:var(--text-faint);font-size:11px;';
                type.textContent = s.type || '';
                label.appendChild(type);
                const link = document.createElement('a');
                link.href = s.url; link.target = '_blank';
                link.title = 'Open ' + s.url; link.textContent = s.url;
                const stop = document.createElement('button');
                stop.className = 'live-server-stop';
                stop.title = 'Stop this server';
                stop.textContent = '✕';
                stop.addEventListener('click', () => stopLiveServer(encodeURIComponent(s.path || '')));
                chip.appendChild(label);
                chip.appendChild(link);
                chip.appendChild(stop);
                items.appendChild(chip);
            }});
        }}
        
        function stopLiveServer(encodedPath) {{
            fetch('/stop-app?path=' + encodedPath).then(r => r.json()).then(() => {{
                showNotification('Stopped server', 'success');
                pollLiveServers();
                setTimeout(refreshPortStates, 600);
            }}).catch(() => showNotification('Error', 'error'));
        }}
        
        function stopAllServers() {{
            fetch('/status').then(r => r.json()).then(d => {{
                const paths = (d.servers || []).map(s => s.path);
                Promise.all(paths.map(p => fetch('/stop-app?path=' + encodeURIComponent(p)))).then(() => {{
                    showNotification('All servers stopped', 'success');
                    pollLiveServers();
                    setTimeout(refreshPortStates, 600);
                }});
            }}).catch(() => showNotification('Error', 'error'));
        }}
        
        function pollLiveServers() {{
            if (!isLocalServer) return;
            fetch('/status').then(r => r.json()).then(d => {{
                renderLiveBar(d.servers || []);
                markRunningPorts(
                    (d.servers || []).map(s => ({{ port: s.port, listening: true }}))
                );
            }}).catch(() => {{}});
        }}
        
        setInterval(pollLiveServers, 5000);

        /* ---- Legend ---- */
        function toggleLegend(forceOpen) {{
            const p = document.getElementById('legendPanel');
            if (!p) return;
            const open = (typeof forceOpen === 'boolean') ? forceOpen : (p.style.display === 'none');
            p.style.display = open ? '' : 'none';
            try {{ localStorage.setItem('dashboardLegendOpen', open ? 'true' : 'false'); }} catch (e) {{}}
        }}

        /* ---- Shutdown dashboard server ---- */
        function shutdownDashboard() {{
            if (!isLocalServer) {{ showNotification('Not running as a server', 'info'); return; }}
            if (!confirm('Stop the Project Launcher server?')) return;
            fetch('/shutdown').then(() => {{
                document.body.innerHTML = '<div style="font-family:-apple-system,sans-serif;background:var(--bg);color:var(--text);height:100vh;display:flex;align-items:center;justify-content:center;flex-direction:column;gap:16px"><h2>Server stopped</h2><p style="color:var(--text-faint)">Run <code>python3 server.py</code> in the kyProjects folder to restart.</p></div>';
            }}).catch(() => {{}});
        }}

        if (isLocalServer) {{ pollLiveServers(); refreshPortStates(); }}
        if ('serviceWorker' in navigator) {{
            navigator.serviceWorker.register('sw.js');
        }}
    </script>
</body>
</html>
'''
    
    return page


def _sanitize_public_html(page: str) -> str:
    """Strip absolute home paths from public output ("/Users/<name>/x" -> "~/x")."""
    home = str(Path.home())
    page = page.replace(home, '~')
    # Catch any other user's absolute macOS home path too.
    page = re.sub(r'/Users/[A-Za-z0-9._-]+', '~', page)
    return page


def _check_public_leaks(page: str):
    """Safety net for --public output. Returns (blocking, warnings).

    Blocking leaks: absolute /Users/ paths, or an exact "owner/name" slug of a
    private repo. Bare private repo names are only warnings, because they can
    coincide with public descriptions/titles (e.g. "magic gems")."""
    blocking, warnings = [], []
    if '/Users/' in page:
        blocking.append("absolute /Users/ path present")
    try:
        cache = github_repos.load_cache()
    except Exception:
        cache = {}
    for full, entry in cache.items():
        if not entry.get('private'):
            continue
        # Word boundary so e.g. private "owner/magicGem" doesn't match the
        # public "owner/magicGemWeb".
        if re.search(re.escape(full) + r'\b', page):
            blocking.append(f"private repo slug: {full}")
            continue
        name = entry.get('name') or ''
        if len(name) >= 4 and re.search(r'\b' + re.escape(name) + r'\b', page):
            warnings.append(f"private repo name appears (verify it's coincidental): {name}")
    return blocking, warnings


def main(argv=None):
    import argparse
    global PUBLIC_MODE

    parser = argparse.ArgumentParser(description="Generate the Cursor project dashboard.")
    parser.add_argument('--public', action='store_true',
                        help="Sanitized shareable dashboard: public GitHub repos only, "
                             "no home-folder scan, no absolute paths. "
                             f"Writes {PUBLIC_OUTPUT_FILE.name} by default. "
                             "Also rewrites repos.json / repo_groups.json as public-only.")
    parser.add_argument('--publish-json', action='store_true',
                        help="Write public-only repos.json and repo_groups.json from "
                             "the gitignored *.local.json files, then exit.")
    parser.add_argument('--output', type=Path, default=None,
                        help="Override the output file path.")
    args = parser.parse_args(argv)

    if args.publish_json and not args.public:
        written = write_public_identity_files()
        print(f"🪪 Wrote public repos.json ({written['public_repos']} repos) "
              f"and repo_groups.json ({written['public_groups']} groups)")
        for path in (REPOS_FILE, GROUPS_FILE):
            blocking, warnings = _check_public_leaks(path.read_text(encoding="utf-8"))
            for w in warnings:
                print(f"⚠️  {path.name}: {w}")
            if blocking:
                print(f"❌ {path.name} still has private data:")
                for leak in blocking:
                    print(f"   - {leak}")
                return
        return

    PUBLIC_MODE = args.public
    out_file = args.output or (PUBLIC_OUTPUT_FILE if PUBLIC_MODE else OUTPUT_FILE)
    if PUBLIC_MODE:
        print("🌐 PUBLIC mode: only repos public on GitHub, no home scan, no local paths")
        projects = []
    else:
        print("🔍 Scanning CODING folder for all projects...")
        projects = find_all_projects()

        if not projects:
            print("❌ No projects found!")
            return

        print(f"✅ Found {len(projects)} projects")

        # Stats
        pinned = [p for p in projects if p['is_pinned']]
        with_catalogue = [p for p in projects if p['has_catalogue']]
        cursor_recent = [p for p in projects if p['cursor_recent_idx'] is not None]

        agent_groups = [p for p in projects if p['category'] == 'AGENTS']
        active_agents = sum(1 for p in agent_groups if not p.get('is_stale'))
        stale_agents = len(agent_groups) - active_agents
        print(f"📌 {len(pinned)} pinned")
        print(f"📋 {len(with_catalogue)} with catalogue.json")
        print(f"🕐 {len(cursor_recent)} in IDE recent")
        print(f"🤖 {len(agent_groups)} agent groups ({active_agents} active, {stale_agents} stale)")

    print("📝 Generating HTML dashboard...")
    html = generate_html(projects)

    if PUBLIC_MODE:
        written = write_public_identity_files()
        print(f"🪪 Wrote public repos.json ({written['public_repos']} repos) "
              f"and repo_groups.json ({written['public_groups']} groups)")
        html = _sanitize_public_html(html)
        blocking, warnings = _check_public_leaks(html)
        for path in (REPOS_FILE, GROUPS_FILE):
            extra_b, extra_w = _check_public_leaks(path.read_text(encoding="utf-8"))
            blocking.extend(f"{path.name}: {x}" for x in extra_b)
            warnings.extend(f"{path.name}: {x}" for x in extra_w)
        for w in warnings:
            print(f"⚠️  {w}")
        if blocking:
            print("❌ Public dashboard NOT written — private data detected:")
            for leak in blocking:
                print(f"   - {leak}")
            return
    
    out_file.parent.mkdir(parents=True, exist_ok=True)
    with open(out_file, 'w', encoding='utf-8') as f:
        f.write(html)
    
    print(f"✅ Dashboard generated: {out_file}")
    
    # Category summary
    print(f"\n📊 Projects by category:")
    by_cat = {}
    for p in projects:
        cat = p['category']
        by_cat[cat] = by_cat.get(cat, 0) + 1
    
    for cat in MAIN_CATEGORIES + ["OTHER", "HOME", "AGENTS"]:
        if cat in by_cat:
            print(f"   {cat}: {by_cat[cat]}")


if __name__ == '__main__':
    main()
