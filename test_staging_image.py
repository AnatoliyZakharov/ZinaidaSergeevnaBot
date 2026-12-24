"""The Web stand image has every module it imports, and the bot image has none of them."""
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "ci"))
from check_docker_packaging import parse_dockerfile  # noqa: E402

LIST_MODULES = """
import sys
from pathlib import Path
import saas_demo, staging.backup
root = Path(sys.argv[1])
for module in list(sys.modules.values()):
    path = getattr(module, "__file__", None)
    if path and root in Path(path).parents and "site-packages" not in path:
        print(Path(path).relative_to(root).as_posix())
"""


def copied(dockerfile):
    return {source for item in parse_dockerfile((ROOT / dockerfile).read_text(encoding="utf-8")).copies
            for source in item.sources}


def pattern(rule):
    rule = re.escape(rule.rstrip("/")).replace(r"\*\*/", "(?:.*/)?").replace(r"\*\*", ".*")
    return rule.replace(r"\*", "[^/]*")


class StagingImageTests(unittest.TestCase):
    def test_image_contains_exactly_the_imported_modules(self):
        result = subprocess.run([sys.executable, "-c", LIST_MODULES, str(ROOT)], cwd=ROOT,
                                capture_output=True, text=True, check=True)
        imported = set(result.stdout.split())
        self.assertIn("neuroday_web_guard.py", imported)
        self.assertEqual({name for name in copied("staging/Dockerfile") if name.endswith(".py")}, imported)

    def test_build_context_admits_only_what_is_copied(self):
        # A Docker rule for a folder also covers everything inside it; the last matching rule wins.
        rules = [line for line in (ROOT / "staging/Dockerfile.dockerignore").read_text(encoding="utf-8").splitlines()
                 if line and not line.startswith("#")]
        self.assertEqual(rules[0], "**")
        self.assertTrue(all(rule.startswith("!") for rule in rules[1:]))

        def admitted(name):
            paths = [name, *(parent.as_posix() for parent in Path(name).parents if parent != Path("."))]
            return any(re.fullmatch(pattern(rule[1:]), path) for rule in rules[1:] for path in paths)

        tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout.split()
        needed = {name for name in tracked for source in copied("staging/Dockerfile")
                  if name == source or name.startswith(source + "/")}
        self.assertIn("demo_web/app.js", needed)
        extra = {name for name in tracked if admitted(name)} - needed
        self.assertEqual({name for name in extra if not re.fullmatch(r"neuroday_\w+\.py", name)}, set())
        self.assertEqual({name for name in needed if not admitted(name)}, set())
        for private in ("bot.db", ".env", "main.py", "crypto.py", ".git/config", "staging/runtime/.env",
                        "staging/runtime/tls/dev.key", "staging/runtime/data/workspace.sqlite",
                        "staging/runtime/mail/anna@neuroday.test-1.txt", "demo_web/copy.sqlite", "calendar_data/.env"):
            self.assertFalse(admitted(private), private)

    def test_bot_image_has_no_web_modules(self):
        web = copied("staging/Dockerfile") - {"requirements.txt", "my_tasks.py", "mymeet_payload.py"}
        self.assertFalse(web & copied("Dockerfile"))


class PrepareStandTests(unittest.TestCase):
    def prepare(self, *arguments):
        return subprocess.run(["bash", str(ROOT / "staging/prepare.sh"), *arguments], capture_output=True, text=True)

    def test_only_own_folder_is_prepared(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            stand = root / "new stand"
            for _ in range(2):  # a prepared folder may be prepared again, the key stays
                self.assertEqual(self.prepare(str(stand)).returncode, 0)
                key = (stand / "tls/dev.key").read_bytes()
            self.assertEqual(self.prepare(str(stand)).returncode, 0)
            self.assertEqual((stand / "tls/dev.key").read_bytes(), key)
            self.assertEqual(stand.stat().st_mode & 0o777, 0o700)
            self.assertEqual((stand / ".env").stat().st_mode & 0o777, 0o600)

            project = root / "project"
            project.mkdir(mode=0o755)
            (project / ".env").write_text("OWN=1\n")
            unreadable = root / "unreadable"
            unreadable.mkdir()
            (unreadable / ".env").write_text("OWN=2\n")
            unreadable.chmod(0o300)
            (root / "link").symlink_to(stand)
            for refused in ((str(project),), (str(unreadable),), (str(root / "link"),), ("",), ("relative",), (str(root / "a"), "b"),
                            *((str(root / name),) for name in ("a:b", "a$b", "a #b", "a\nZINA_UID=0", "a'b", "a ", 'a"b'))):
                self.assertEqual(self.prepare(*refused).returncode, 1, refused)
            self.assertEqual({path.name for path in root.iterdir()}, {"new stand", "project", "unreadable", "link"})
            self.assertEqual(unreadable.stat().st_mode & 0o777, 0o300)
            unreadable.chmod(0o700)
            self.assertEqual((unreadable / ".env").read_text(), "OWN=2\n")
            self.assertEqual((project / ".env").read_text(), "OWN=1\n")
            self.assertEqual(project.stat().st_mode & 0o777, 0o755)
            self.assertEqual(sorted(path.name for path in project.iterdir()), [".env"])


if __name__ == "__main__":
    unittest.main()
