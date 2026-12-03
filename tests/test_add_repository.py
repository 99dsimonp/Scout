import os
import stat
import tempfile
import unittest
from pathlib import Path

from scout.add_repository import add_repository
from scout.config import load_config

CONFIG = """[bitbucket]
workspace = "ws"

[[bitbucket.repositories]]
slug = "app"
clone_url = "git@bitbucket.org:ws/app.git"  # keep this comment

[comments]
critical_enabled = true"""


class AddRepositoryTests(unittest.TestCase):
    def run_command(self, config_text, answers):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "config.toml"
        path.write_text(config_text, encoding="utf-8")
        os.chmod(path, 0o640)
        pending = iter(answers)
        output = []
        code = add_repository(str(path), ask=lambda prompt: next(pending), say=output.append)
        return code, path, "\n".join(output)

    def test_appends_repository_with_chosen_options_and_keeps_existing_text(self):
        code, path, _ = self.run_command(CONFIG, [
            "https://bitbucket.org/ws/lib/pull-requests/4",
            "",
            "n",
            "app",
            "y",
            '^release\\d+"x',
            "",
            "^main$",
            "",
            "develop",
        ])

        self.assertEqual(code, 0)
        self.assertTrue(path.read_text(encoding="utf-8").startswith(CONFIG + "\n"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o640)
        repo = load_config(str(path)).bitbucket.repositories[1]
        self.assertEqual(repo.slug, "lib")
        self.assertEqual(repo.clone_url, "git@bitbucket.org:ws/lib.git")
        self.assertFalse(repo.review_enabled)
        self.assertEqual(repo.related_repositories, ["app"])
        self.assertTrue(repo.ignore_draft_pull_requests)
        self.assertEqual(repo.ignored_source_branches, ['^release\\d+"x'])
        self.assertEqual(repo.ignored_target_branches, ["^main$"])
        self.assertEqual(repo.context_ref, "develop")

    def test_asks_again_for_configured_slug(self):
        code, path, output = self.run_command(CONFIG, ["app", "lib", "", "", "", "", "", "", ""])

        self.assertEqual(code, 0)
        self.assertIn("repository app is already in the configuration", output)
        self.assertEqual(
            [repo.slug for repo in load_config(str(path)).bitbucket.repositories],
            ["app", "lib"],
        )

    def test_does_not_write_configuration_that_does_not_parse(self):
        inline_repositories = (
            '[bitbucket]\nworkspace = "ws"\n'
            'repositories = [{ slug = "app", clone_url = "git@bitbucket.org:ws/app.git" }]\n'
        )

        code, path, output = self.run_command(inline_repositories, ["lib", "", "", "", "", "", "", ""])

        self.assertEqual(code, 1)
        self.assertIn("Scout did not write it", output)
        self.assertEqual(path.read_text(encoding="utf-8"), inline_repositories)
        self.assertEqual(os.listdir(path.parent), ["config.toml"])


if __name__ == "__main__":
    unittest.main()
