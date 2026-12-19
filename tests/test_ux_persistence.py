#!/usr/bin/env python3
"""Tests for dashboard UX/GUI localStorage persistence and early-press completion feedback."""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import generate_dashboard as gd


class DashboardUxPersistenceTest(unittest.TestCase):
    def _sample_local_project(self):
        return {
            "id": "demo-app",
            "title": "Demo App",
            "path": "/Users/test/demo-app",
            "rel_path": "~/demo-app",
            "category": "TOOLS",
            "oneLiner": "A demo app",
            "description": "A demo app",
            "tags": [],
            "status": "active",
            "has_catalogue": False,
            "screenshot_path": None,
            "runnable": True,
            "server_port": 5173,
            "port_designated": True,
            "port_conflict": False,
            "is_pinned": False,
            "is_stale": False,
            "mtime": 1700000000,
            "last_commit_ts": 1700000000,
            "last_commit_rel": "1 day ago",
            "source": "local",
            "git": {
                "is_repo": True,
                "current_branch": "main",
                "has_remote": False,
                "uncommitted": 2,
                "branches": [{"name": "main", "current": True, "ahead": 0, "behind": 0}],
            },
        }

    def test_all_gui_settings_persisted_in_local_storage(self):
        prev = gd.PUBLIC_MODE
        gd.PUBLIC_MODE = False
        try:
            with mock.patch.object(gd.github_repos, "load_remote_projects", return_value=[]):
                html_out = gd.generate_html([self._sample_local_project()])

            for key in [
                "dashboardTheme",
                "dashboardView",
                "dashboardTableCols",
                "dashboardTableActsV2",
                "dashboardTableSort",
                "dashboardGridSort",
                "dashboardLocFilter",
                "dashboardVisFilter",
                "dashboardGroupFilter",
                "dashboardShowAgents",
                "dashboardShowStaleAgents",
                "dashboardActGuideOpen",
                "dashboardLegendOpen",
                "preferredEditor",
                "showOsxFolders",
            ]:
                self.assertIn(key, html_out, f"Missing localStorage key: {key}")

            # Verify restore logic hooks exist
            self.assertIn("sortTable(parsed.col,", html_out)
            self.assertIn("sortGrid(savedGridSort)", html_out)
            self.assertIn("toggleActGuide(true)", html_out)
            self.assertIn("toggleLegend(true)", html_out)
        finally:
            gd.PUBLIC_MODE = prev

    def test_early_press_completion_feedback_present(self):
        prev = gd.PUBLIC_MODE
        gd.PUBLIC_MODE = False
        try:
            with mock.patch.object(gd.github_repos, "load_remote_projects", return_value=[]):
                html_out = gd.generate_html([self._sample_local_project()])

            self.assertIn("function markBtnCompleted(", html_out)
            self.assertIn("function markProjectActionDone(", html_out)
            self.assertIn("function setBtnBusy(", html_out)
            self.assertIn("@keyframes btnEarlyPress", html_out)
            self.assertIn("just-done", html_out)
            self.assertIn('data-path="/Users/test/demo-app"', html_out)
            self.assertIn('data-act="commit"', html_out)
            self.assertIn('data-act="publish"', html_out)
            self.assertIn('data-act="catalogue"', html_out)
            self.assertIn('data-act="screenshot"', html_out)
        finally:
            gd.PUBLIC_MODE = prev

    def test_public_dashboard_does_not_leak_data_path(self):
        prev = gd.PUBLIC_MODE
        gd.PUBLIC_MODE = True
        try:
            with mock.patch.object(gd.github_repos, "load_public_projects", return_value=[]):
                html_out = gd.generate_html([])
            blocking, _ = gd._check_public_leaks(html_out)
            self.assertEqual(blocking, [])
        finally:
            gd.PUBLIC_MODE = prev


if __name__ == "__main__":
    unittest.main()
