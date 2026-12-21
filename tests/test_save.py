"""pipeline/save.sh: how a run's data gets to GitHub. Tried here against a practice copy on this computer."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "pipeline" / "save.sh"
ME = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.test", "GIT_COMMITTER_NAME": "t",
      "GIT_COMMITTER_EMAIL": "t@example.test", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


@unittest.skipUnless(shutil.which("git") and shutil.which("bash"), "needs git and bash")
class Save(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.origin = self.tmp / "origin.git"      # stands in for GitHub
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", str(self.origin))
        seed = self.clone("seed")
        self.write(seed, "data/deals.json", "day 1")
        self.write(seed, "site/index.html", "app")
        self.write(seed, "pipeline/code.py", "v1")
        self.git(seed, "add", "-A")
        self.git(seed, "commit", "-q", "-m", "start")
        self.git(seed, "push", "-q", "origin", "HEAD:main")
        self.run_dir = self.clone("run")           # the robot's checkout
        self.other = self.clone("other")           # someone else changing the repo meanwhile

    def git(self, where, *args):
        r = subprocess.run(["git", *args], cwd=where, env={**os.environ, **ME}, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def clone(self, name):
        self.git(self.tmp, "clone", "-q", str(self.origin), name)
        return self.tmp / name

    def write(self, where, name, text):
        (where / name).parent.mkdir(parents=True, exist_ok=True)
        (where / name).write_text(text)

    def push_from_other(self, name, text):
        self.write(self.other, name, text)
        self.git(self.other, "add", "-A")
        self.git(self.other, "commit", "-q", "-m", "someone else")
        self.git(self.other, "push", "-q", "origin", "HEAD:main")

    def save(self, *args):
        env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull,
               "SAVE_TO": str(self.origin), "GITHUB_REF_NAME": "main"}
        return subprocess.run(["bash", str(SCRIPT), *args], cwd=self.run_dir, env=env, capture_output=True, text=True)

    def published(self, name):
        return self.git(self.tmp, "--git-dir", str(self.origin), "show", f"main:{name}")

    def log(self):
        return self.git(self.tmp, "--git-dir", str(self.origin), "log", "--format=%an|%s", "main").splitlines()

    def test_saves_what_the_run_changed(self):
        self.write(self.run_dir, "data/deals.json", "day 2")
        self.write(self.run_dir, "site/deals/wings.html", "page")
        r = self.save("Daily deals update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.published("data/deals.json"), "day 2")
        self.assertEqual(self.published("site/deals/wings.html"), "page")
        self.assertRegex(self.log()[0], r"^foodish-bot\|Daily deals update \d{4}-\d\d-\d\d$")

    def test_nothing_changed_is_fine_and_adds_nothing(self):
        r = self.save("Daily deals update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.log(), ["t|start"])

    def test_two_saves_in_one_run(self):
        """Deals first, then the note that the alerts went out."""
        self.write(self.run_dir, "data/deals.json", "day 2")
        self.assertEqual(self.save("Daily deals update").returncode, 0)
        self.write(self.run_dir, "data/alerts_sent.json", "sent")
        r = self.save("Daily alerts sent")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.published("data/alerts_sent.json"), "sent")
        self.assertEqual([line.split("|")[1][:17] for line in self.log()[:2]], ["Daily alerts sent", "Daily deals updat"])

    def test_only_data_and_site_are_saved(self):
        self.write(self.run_dir, "data/deals.json", "day 2")
        self.write(self.run_dir, "scratch/notes.txt", "left over by a step")
        self.assertEqual(self.save("Daily deals update").returncode, 0)
        names = self.git(self.tmp, "--git-dir", str(self.origin), "ls-tree", "-r", "--name-only", "main").splitlines()
        self.assertEqual(sorted(names), ["data/deals.json", "pipeline/code.py", "site/index.html"])

    def test_a_code_change_merged_meanwhile_is_kept(self):
        self.push_from_other("pipeline/code.py", "v2")
        self.write(self.run_dir, "data/deals.json", "day 2")
        r = self.save("Daily deals update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.published("pipeline/code.py"), "v2")
        self.assertEqual(self.published("data/deals.json"), "day 2")

    def test_this_runs_copy_wins_when_both_changed_the_same_data(self):
        self.push_from_other("data/deals.json", "someone else's older read")
        self.write(self.run_dir, "data/deals.json", "day 2")
        r = self.save("Daily deals update")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.published("data/deals.json"), "day 2")

    def test_it_must_be_told_what_the_save_is(self):
        self.write(self.run_dir, "data/deals.json", "day 2")
        self.assertNotEqual(self.save().returncode, 0)
        self.assertEqual(self.published("data/deals.json"), "day 1")

    def test_the_token_never_goes_into_the_saved_settings(self):
        self.write(self.run_dir, "data/deals.json", "day 2")
        self.assertEqual(self.save("Daily deals update").returncode, 0)
        config = (self.run_dir / ".git" / "config").read_text()
        self.assertNotIn("x-access-token", config)
        self.assertNotIn(str(self.origin), config.replace(f"url = {self.origin}", ""))  # nothing added beyond the clone's own address


if __name__ == "__main__":
    unittest.main()
