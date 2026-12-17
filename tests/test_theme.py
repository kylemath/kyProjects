#!/usr/bin/env python3
"""Tests for dashboard light/dark theme support and system default tracking."""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import generate_dashboard as gd


class DashboardThemeTest(unittest.TestCase):
    def test_local_dashboard_has_light_theme_tokens_and_switcher(self):
        prev = gd.PUBLIC_MODE
        gd.PUBLIC_MODE = False
        try:
            with mock.patch.object(gd.github_repos, "load_remote_projects", return_value=[]):
                html_out = gd.generate_html([])
            self.assertIn('<meta name="color-scheme" content="light dark">', html_out)
            self.assertIn(':root[data-theme="light"]', html_out)
            self.assertIn("--card-bg:#e1e5ee;", html_out)
            self.assertIn("prefers-color-scheme: light", html_out)
            self.assertIn('id="themeSwitcher"', html_out)
            self.assertIn("setTheme('auto')", html_out)
            self.assertIn("setTheme('light')", html_out)
            self.assertIn("setTheme('dark')", html_out)
            self.assertIn("localStorage.getItem('dashboardTheme')", html_out)
            self.assertIn("localStorage.setItem('dashboardTheme'", html_out)
        finally:
            gd.PUBLIC_MODE = prev

    def test_public_dashboard_includes_theme_switcher(self):
        prev = gd.PUBLIC_MODE
        gd.PUBLIC_MODE = True
        try:
            with mock.patch.object(gd.github_repos, "load_public_projects", return_value=[]):
                html_out = gd.generate_html([])
            self.assertIn('id="themeSwitcher"', html_out)
            self.assertIn(':root[data-theme="light"]', html_out)
            blocking, _ = gd._check_public_leaks(html_out)
            self.assertEqual(blocking, [])
        finally:
            gd.PUBLIC_MODE = prev


if __name__ == "__main__":
    unittest.main()
