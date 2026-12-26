"""Exercise release numbering against disposable Git repositories."""
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.release_version import release_tag


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.repo = Path(temp.name)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Release Test")
        self.git("config", "user.email", "test@example.invalid")
        self.commit("chore: initial commit")

    def git(self, *args):
        subprocess.run(["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
                       cwd=self.repo, check=True)

    def commit(self, message):
        self.git("commit", "-q", "--allow-empty", "-m", message)

    def test_initial_and_preview(self):
        self.git("tag", "v3.0.0-beta.1")
        self.git("tag", "other")
        self.assertEqual(release_tag(self.repo), "v0.1.0")
        self.git("tag", "v0.1.0")  # preview did not create a tag

    def test_repeated_build_and_numeric_order(self):
        self.git("tag", "v1.9.9")
        self.commit("feat: before release")
        self.git("tag", "-a", "v1.10.0", "-m", "Published")
        self.assertEqual(release_tag(self.repo), "v1.10.0")
        self.commit("fix(bot): correct status")
        self.assertEqual(release_tag(self.repo), "v1.10.1")

    def test_highest_change_wins(self):
        self.git("tag", "v1.2.3")
        self.commit("feat(bot): add tracking")
        self.commit("fix: adjust wording")
        self.assertEqual(release_tag(self.repo), "v1.3.0")
        self.commit("refactor!: remove old protocol")
        self.assertEqual(release_tag(self.repo), "v2.0.0")

    def test_breaking_footer(self):
        self.git("tag", "v0.2.4")
        self.commit("feat: update endpoint\n\nBREAKING CHANGE: new payload")
        self.assertEqual(release_tag(self.repo), "v1.0.0")

    def test_unrelated_release(self):
        self.git("switch", "-q", "-c", "other")
        self.commit("fix: later release")
        self.git("tag", "v1.2.0")
        self.git("switch", "-q", "main")
        with self.assertRaises(ValueError):
            release_tag(self.repo)
