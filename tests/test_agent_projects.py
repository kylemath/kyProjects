#!/usr/bin/env python3
"""Tests for discovering project-like folders inside agent directories."""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import generate_dashboard as gd


class AgentProjectDiscoveryTest(unittest.TestCase):
    def test_looks_like_project_filters_empty_and_dotfile_only_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty = root / "empty"
            empty.mkdir()
            self.assertFalse(gd._looks_like_project(empty))

            dot_only = root / "dot_only"
            (dot_only / ".agents").mkdir(parents=True)
            (dot_only / ".DS_Store").write_text("")
            self.assertFalse(gd._looks_like_project(dot_only))

            wrapper = root / "wrapper"
            (wrapper / "sub1").mkdir(parents=True)
            (wrapper / "sub2").mkdir(parents=True)
            self.assertFalse(gd._looks_like_project(wrapper))

            web_proj = root / "web_proj"
            web_proj.mkdir()
            (web_proj / "index.html").write_text("<h1>Hi</h1>")
            self.assertTrue(gd._looks_like_project(web_proj))

            py_proj = root / "py_proj"
            py_proj.mkdir()
            (py_proj / "solve.py").write_text("print(1)\n")
            (py_proj / "notes.md").write_text("# Notes\n")
            self.assertTrue(gd._looks_like_project(py_proj))

            git_wt = root / "git_wt"
            git_wt.mkdir()
            (git_wt / ".git").write_text("gitdir: /nonexistent/parent/.git/worktrees/wt1\n")
            (git_wt / "src").mkdir()
            self.assertTrue(gd._looks_like_project(git_wt))

    def test_orphaned_worktree_detected_in_git_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "orphan"
            wt.mkdir()
            (wt / ".git").write_text("gitdir: /nonexistent/repo/.git/worktrees/orphan\n")
            (wt / "app.py").write_text("print('hi')\n")
            (wt / "README.md").write_text("# Orphan\n")

            info = gd.get_git_info(wt)
            self.assertFalse(info["is_repo"])
            self.assertTrue(info["orphaned_worktree"])
            self.assertEqual(info["file_count"], 3)

    def test_scan_agent_projects_covers_claude_cursor_antigravity_codex(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Per-project .claude/worktrees
            proj = root / "MyRepo"
            claude_wt = proj / ".claude" / "worktrees" / "fix-bug"
            claude_wt.mkdir(parents=True)
            (claude_wt / "index.html").write_text("<h1>wt</h1>")

            # 2. Cursor worktrees (~/.cursor/worktrees/<repo>/<id>)
            cursor_root = root / ".cursor" / "worktrees"
            cursor_wt = cursor_root / "Golem" / "abc12"
            cursor_wt.mkdir(parents=True)
            (cursor_wt / "app.py").write_text("pass\n")

            # 3. Claude global dir + internal dir (must be skipped) + scratch
            claude_dir = root / ".claude"
            (claude_dir / "projects" / "-Users-me-proj").mkdir(parents=True)
            (claude_dir / "projects" / "-Users-me-proj" / "README.md").write_text("log")
            claude_direct = claude_dir / "standalone-app"
            claude_direct.mkdir(parents=True)
            (claude_direct / "package.json").write_text('{"name":"standalone"}')
            claude_wt_global = claude_dir / "worktrees"
            claude_scratch = root / "claude-scratch"
            empty_scratch = claude_scratch / "org" / "sess" / "scratch-empty"
            empty_scratch.mkdir(parents=True)
            real_scratch = claude_scratch / "org" / "sess" / "scratch-demo"
            real_scratch.mkdir(parents=True)
            (real_scratch / "index.html").write_text("<p>hi</p>")

            # 4. Antigravity worktrees + dotfile-only scratch (must be skipped)
            agy_wt_root = root / "agy-wt"
            agy_empty = agy_wt_root / "empty-uuid"
            agy_empty.mkdir(parents=True)
            agy_real = agy_wt_root / "demo-wt"
            agy_real.mkdir(parents=True)
            (agy_real / "main.py").write_text("pass\n")

            agy_scratch_root = root / "agy-scratch"
            (agy_scratch_root / "teamwork" / "u1" / ".agents").mkdir(parents=True)

            # 5. Codex worktrees
            codex_dir = root / ".codex"
            codex_wt_root = codex_dir / "worktrees"
            codex_wt = codex_wt_root / "run1" / "cool-app"
            codex_wt.mkdir(parents=True)
            (codex_wt / "pyproject.toml").write_text("[project]\nname='cool'\n")

            local_projects = [{"path": str(proj), "title": "MyRepo", "category": "HOME"}]
            seen = {str(proj)}

            with mock.patch.object(gd, "CURSOR_WORKTREES_DIR", cursor_root), \
                 mock.patch.object(gd, "CLAUDE_DIR", claude_dir), \
                 mock.patch.object(gd, "CLAUDE_WORKTREES_DIR", claude_wt_global), \
                 mock.patch.object(gd, "CLAUDE_SCRATCH_DIR", claude_scratch), \
                 mock.patch.object(gd, "ANTIGRAVITY_AGENT_DIRS", [
                     ("antigravity-worktree", agy_wt_root, 2),
                     ("antigravity-scratch", agy_scratch_root, 2),
                 ]), \
                 mock.patch.object(gd, "CODEX_DIR", codex_dir), \
                 mock.patch.object(gd, "CODEX_AGENT_DIRS", [
                     ("codex-worktree", codex_wt_root, 2),
                 ]):
                found = gd.scan_agent_projects(local_projects, [], [], seen)

            found_paths = {Path(p["path"]) for p in found}
            self.assertEqual(found_paths, {
                claude_wt,
                cursor_wt,
                claude_direct,
                real_scratch,
                agy_real,
                codex_wt,
            })
            by_path = {Path(p["path"]): p for p in found}
            self.assertEqual(by_path[cursor_wt]["title"], "Golem · abc12")
            self.assertEqual(by_path[cursor_wt]["category"], "AGENTS")
            self.assertIn("cursor-agent", by_path[cursor_wt]["tags"])
            self.assertEqual(by_path[claude_wt]["title"], "MyRepo · fix-bug")
            self.assertIn("claude-code", by_path[claude_wt]["tags"])
            self.assertIn("antigravity-worktree", by_path[agy_real]["tags"])
            self.assertIn("codex-worktree", by_path[codex_wt]["tags"])

    def test_public_mode_never_scans_agent_projects(self):
        prev = gd.PUBLIC_MODE
        gd.PUBLIC_MODE = True
        try:
            with mock.patch.object(gd, "scan_agent_projects") as scan_agents, \
                 mock.patch.object(gd, "CODING_ROOT", Path("/nonexistent-coding-root")):
                gd.find_all_projects()
            scan_agents.assert_not_called()
        finally:
            gd.PUBLIC_MODE = prev

    def test_groups_worktrees_by_prefix_and_flags_stale(self):
        now = 1_800_000_000.0
        old = now - (90 * 86400)
        recent = now - (3 * 86400)
        entries = [
            {
                "id": "wt1", "title": "Golem · wt1", "path": "/tmp/Golem/wt1",
                "rel_path": "~/.cursor/worktrees/Golem/wt1", "category": "AGENTS",
                "agent_prefix": "Golem", "agent_source": "cursor-agent",
                "mtime": old - 1000, "last_commit_ts": 0, "tags": ["cursor-agent"],
                "git": {"is_repo": False, "orphaned_worktree": True, "uncommitted": 0, "file_count": 10},
            },
            {
                "id": "wt2", "title": "Golem · wt2", "path": "/tmp/Golem/wt2",
                "rel_path": "~/.cursor/worktrees/Golem/wt2", "category": "AGENTS",
                "agent_prefix": "Golem", "agent_source": "cursor-agent",
                "mtime": old, "last_commit_ts": 0, "tags": ["cursor-agent"],
                "git": {"is_repo": False, "orphaned_worktree": True, "uncommitted": 0, "file_count": 12},
            },
            {
                "id": "fresh", "title": "ActiveRepo · fresh", "path": "/tmp/ActiveRepo/fresh",
                "rel_path": "~/ActiveRepo/.claude/worktrees/fresh", "category": "AGENTS",
                "agent_prefix": "ActiveRepo", "agent_source": "claude-code",
                "mtime": recent, "last_commit_ts": 0, "tags": ["claude-code"],
                "git": {"is_repo": True, "orphaned_worktree": False, "uncommitted": 0, "file_count": 0},
            },
        ]
        grouped = gd._group_agent_projects(entries, now_ts=now)
        self.assertEqual(len(grouped), 2)
        by_prefix = {g["agent_prefix"]: g for g in grouped}
        golem = by_prefix["Golem"]
        self.assertEqual(golem["title"], "Golem")
        self.assertEqual(golem["agent_count"], 2)
        self.assertTrue(golem["is_stale"])
        self.assertEqual([i["name"] for i in golem["agent_group_items"]], ["wt2", "wt1"])

        active = by_prefix["ActiveRepo"]
        self.assertEqual(active["agent_count"], 1)
        self.assertFalse(active["is_stale"])


if __name__ == "__main__":
    unittest.main()
