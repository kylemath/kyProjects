#!/usr/bin/env python3
"""Tests for Antigravity IDE + Cursor multi-editor support and recent tracking."""

import json
import os
import sqlite3
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server
import generate_dashboard as gd


class EditorResolutionTest(unittest.TestCase):
    def setUp(self):
        self._orig_cache = dict(server._EDITOR_CMD_CACHE)
        server._EDITOR_CMD_CACHE.clear()

    def tearDown(self):
        server._EDITOR_CMD_CACHE.clear()
        server._EDITOR_CMD_CACHE.update(self._orig_cache)

    def test_normalize_editor(self):
        self.assertEqual(server.normalize_editor("antigravity"), "antigravity")
        self.assertEqual(server.normalize_editor("antigravity-ide"), "antigravity")
        self.assertEqual(server.normalize_editor("AGY"), "antigravity")
        self.assertEqual(server.normalize_editor("cursor"), "cursor")

    def test_resolve_editor_cmd_uses_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_bin = Path(tmp) / "fake-agy"
            fake_bin.write_text("#!/bin/sh\nexit 0\n")
            fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CMD": str(fake_bin)}):
                server._EDITOR_CMD_CACHE.clear()
                self.assertEqual(server.resolve_editor_cmd("antigravity"), str(fake_bin))

    def test_default_editor_prefers_antigravity_when_installed(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("CL_EDITOR", None)
            with mock.patch.object(server, "is_editor_installed", side_effect=lambda e: e == "antigravity"):
                self.assertEqual(server.default_editor(), "antigravity")
            with mock.patch.object(server, "is_editor_installed", side_effect=lambda e: e == "cursor"):
                self.assertEqual(server.default_editor(), "cursor")

    def test_open_editor_spawns_new_window(self):
        handler = server.CursorLauncherHandler.__new__(server.CursorLauncherHandler)
        with mock.patch.object(server, "resolve_editor_cmd", return_value="/fake/antigravity-ide"), \
             mock.patch.object(server.subprocess, "Popen") as popen:
            ok = handler.open_editor("/tmp/myproj", editor="antigravity", new_window=True)
        self.assertTrue(ok)
        popen.assert_called_once()
        args = popen.call_args[0][0]
        self.assertEqual(args, ["/fake/antigravity-ide", "-n", "/tmp/myproj"])


class EditorRecentVscdbTest(unittest.TestCase):
    def _make_vscdb(self, db_path: Path, uris):
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
        payload = json.dumps({"entries": [{"folderUri": u} for u in uris]})
        conn.execute(
            "INSERT INTO ItemTable (key, value) VALUES (?, ?)",
            ("history.recentlyOpenedPathsList", payload),
        )
        conn.commit()
        conn.close()

    def test_reads_antigravity_and_cursor_vscdb_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            agy_db = Path(tmp) / "agy.vscdb"
            cur_db = Path(tmp) / "cur.vscdb"
            missing = Path(tmp) / "none.json"
            self._make_vscdb(agy_db, [
                "file:///Users/test/cursor-launcher",
                "file:///Users/test/My%20App",
            ])
            self._make_vscdb(cur_db, [
                "file:///Users/test/cursor-launcher",
                "file:///Users/test/OtherProj",
            ])
            with mock.patch.object(gd, "ANTIGRAVITY_STATE_DB", agy_db), \
                 mock.patch.object(gd, "CURSOR_STATE_DB", cur_db), \
                 mock.patch.object(gd, "ANTIGRAVITY_STORAGE", missing), \
                 mock.patch.object(gd, "CURSOR_STORAGE", missing):
                recent = gd.load_editor_recent()
            self.assertEqual(recent, [
                "/Users/test/cursor-launcher",
                "/Users/test/My App",
                "/Users/test/OtherProj",
            ])


class DashboardEditorHtmlTest(unittest.TestCase):
    def test_local_dashboard_has_editor_switcher_and_antigravity_open(self):
        prev = gd.PUBLIC_MODE
        gd.PUBLIC_MODE = False
        try:
            with mock.patch.object(gd.github_repos, "load_remote_projects", return_value=[]):
                html_out = gd.generate_html([])
            self.assertIn('id="editorSwitcher"', html_out)
            self.assertIn("setEditor('antigravity')", html_out)
            self.assertIn("setEditor('cursor')", html_out)
            self.assertIn("/open-in-editor?path=", html_out)
            self.assertIn("antigravity-ide", html_out)
            self.assertIn("mgOpenEditor('antigravity')", html_out)
            self.assertIn("mgOpenEditor('cursor')", html_out)
            self.assertIn('id="visFilterChips"', html_out)
            self.assertIn("setVisFilter(this,'public')", html_out)
            self.assertIn("setVisFilter(this,'private')", html_out)
            self.assertIn("setVisFilter(this,'all')", html_out)
        finally:
            gd.PUBLIC_MODE = prev

    def test_public_dashboard_omits_editor_switcher(self):
        prev = gd.PUBLIC_MODE
        gd.PUBLIC_MODE = True
        try:
            with mock.patch.object(gd.github_repos, "load_public_projects", return_value=[]):
                html_out = gd.generate_html([])
            self.assertNotIn('id="editorSwitcher"', html_out)
            self.assertNotIn('id="visFilterChips"', html_out)
        finally:
            gd.PUBLIC_MODE = prev

    def test_demo_url_link_rendered_on_cards_and_skips_github_repo_urls(self):
        self.assertEqual(
            gd.project_demo_url({"demo_url": "https://kylemath.github.io/demo/"}),
            "https://kylemath.github.io/demo/",
        )
        self.assertEqual(
            gd.project_demo_url({"demo_url": "https://github.com/kylemath/priv"}),
            "",
        )
        card = gd.generate_card_html({
            "id": "demo", "title": "Demo", "oneLiner": "Test", "path": "/tmp/demo",
            "rel_path": "~/demo", "category": "HOME", "tags": [], "is_pinned": False,
            "has_catalogue": True, "screenshot_path": None, "screenshot_url": None,
            "runnable": False, "demo_url": "https://kylemath.github.io/demo/",
            "git": {"is_repo": True, "has_remote": True, "visibility": "public", "uncommitted": 0, "branches": []},
        })
        self.assertIn('href="https://kylemath.github.io/demo/"', card)
        self.assertIn("↗ Live", card)


if __name__ == "__main__":
    unittest.main()
