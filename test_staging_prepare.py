"""staging/prepare.py must not touch files of others and must give Docker only committed files."""
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent
COMMITTED = {"staging/prepare.py", "neuroday_web.py", "demo_web/app.js", "demo_web/assets/icon.svg"}


def snapshot(folder):
    """Names, modes, link counts and contents: everything a refused run must leave as it was."""
    result = {}
    for path in [folder, *sorted(folder.rglob("*"))]:
        info = path.lstat()
        content = os.readlink(path) if path.is_symlink() else None
        if path.is_file() and not path.is_symlink() and os.access(path, os.R_OK):
            content = path.read_bytes()
        result[str(path.relative_to(folder))] = (oct(info.st_mode), info.st_nlink, info.st_ino, content)
    return result


@unittest.skipIf(os.getuid() == 0, "prepare.py refuses to run as root")
class PrepareTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.repo = self.base / "repo"
        for name in COMMITTED:
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(f"committed {name}\n")
        shutil.copy(ROOT / "staging/prepare.py", self.repo / "staging/prepare.py")
        self.git("init", "-q")
        self.commit()
        self.work = self.base / "work"
        self.work.mkdir(mode=0o755)
        self.stand = self.work / "stand"

    def git(self, *arguments):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.test", "-c", "commit.gpgsign=false",
                        *arguments], cwd=self.repo, check=True, capture_output=True)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-qm", "test")

    def prepare(self, *arguments, **environment):
        return subprocess.run([sys.executable, "-I", str(self.repo / "staging/prepare.py"), *map(str, arguments)],
                              capture_output=True, text=True, env={**os.environ, **environment})

    def prepared(self, *arguments, **environment):
        result = self.prepare(*(arguments or (self.stand,)), **environment)
        self.assertEqual(result.returncode, 0, result.stderr)

    def refused(self, path, *more):
        before = snapshot(self.base)
        result = self.prepare(path, *more)
        self.assertEqual(result.returncode, 1, path)
        self.assertIn("Refused", result.stderr)
        self.assertEqual(snapshot(self.base), before, path)

    def context(self):
        folder = self.stand / "context"
        return {path.relative_to(folder).as_posix() for path in folder.rglob("*") if not path.is_dir()}

    def test_new_stand_is_private_and_repeated_run_keeps_data_and_certificate(self):
        self.prepared()
        for name in (".", "data", "tls", "mail"):
            self.assertEqual((self.stand / name).stat().st_mode & 0o777, 0o700, name)
        for name in (".env", "tls/dev.key", "tls/dev.crt"):
            self.assertEqual((self.stand / name).stat().st_mode & 0o777, 0o600, name)
        self.assertIn(f"\nZINA_RUNTIME={self.stand}\n", (self.stand / ".env").read_text())
        (self.stand / "data/workspace.sqlite").write_text("data")
        kept = {name: snapshot(self.stand / name) for name in ("data", "tls", "mail")}
        self.prepared()
        self.assertEqual({name: snapshot(self.stand / name) for name in kept}, kept)
        self.assertEqual({path.name for path in self.stand.iterdir()}, {".env", "data", "tls", "mail", "context"})

    def test_default_folder_and_empty_folder_are_accepted(self):
        self.prepared(self.repo / "staging/runtime")
        self.assertEqual(self.prepare().returncode, 0)
        self.stand.mkdir()
        self.prepared()

    def test_context_has_only_the_files_of_the_commit(self):
        for name in ("neuroday_extra.py", "demo_web/extra.js", "demo_web/extra.html", "demo_web/extra.css",
                     "demo_web/assets/extra.png", "demo_web/assets/extra.svg", ".env", "bot.db"):
            (self.repo / name).write_text("uncommitted")
        (self.repo / "demo_web/app.js").write_text("uncommitted edit")
        (self.repo / "neuroday_staged.py").write_text("staged only")
        self.git("add", "neuroday_staged.py")
        self.prepared()
        self.assertEqual(self.context(), COMMITTED)
        self.assertEqual((self.stand / "context/demo_web/app.js").read_text(), "committed demo_web/app.js\n")
        self.assertEqual((self.stand / "context/demo_web/app.js").stat().st_mode & 0o777, 0o644)

    def test_repeated_run_replaces_the_context(self):
        self.prepared()
        (self.stand / "context/neuroday_planted.py").write_text("planted")
        outside = self.work / "outside"
        outside.write_text("mine")
        (self.stand / "context/link.js").symlink_to(outside)
        (self.repo / "neuroday_new.py").write_text("new")
        self.commit()
        self.prepared()
        self.assertEqual(self.context(), COMMITTED | {"neuroday_new.py"})
        self.assertEqual(outside.read_text(), "mine")

    def test_context_does_not_depend_on_git_variables(self):
        other = self.base / "other"
        other.mkdir()
        subprocess.run(["git", "init", "-q", str(other)], check=True)
        self.prepared(GIT_DIR=str(other / ".git"), GIT_WORK_TREE=str(other), GIT_INDEX_FILE=str(other / "index"))
        self.assertEqual(self.context(), COMMITTED)

    def test_incomplete_export_is_refused(self):
        (self.repo / ".gitattributes").write_text("demo_web/app.js export-ignore\n")
        self.commit()
        result = self.prepare(self.stand)
        self.assertEqual(result.returncode, 1)
        self.assertIn("differs from the commit", result.stderr)
        self.assertFalse((self.stand / "context").exists())

    def test_changed_content_is_refused(self):
        (self.repo / "neuroday_web.py").write_text("$Format:%H$\n")
        self.commit()
        (self.repo / ".git/info").mkdir(exist_ok=True)
        (self.repo / ".git/info/attributes").write_text("neuroday_web.py export-subst\n")
        result = self.prepare(self.stand)
        self.assertEqual(result.returncode, 1)
        self.assertIn("neuroday_web.py", result.stderr)
        self.assertFalse((self.stand / "context").exists())

    def test_failed_run_leaves_no_earlier_context(self):
        self.prepared()
        (self.stand / "data/workspace.sqlite").write_text("data")
        (self.stand / "context/neuroday_planted.py").write_text("planted")
        (self.repo / ".git/HEAD").write_text("ref: refs/heads/missing\n")
        self.assertEqual(self.prepare(self.stand).returncode, 1)
        self.assertEqual({path.name for path in self.stand.iterdir()}, {".env", "data", "tls", "mail"})
        self.assertEqual((self.stand / "data/workspace.sqlite").read_text(), "data")

    def test_documented_start_stops_after_a_failed_preparation(self):
        text = (ROOT / "docs/NEURODAY_WEB.md").read_text(encoding="utf-8")
        block, = [part.split("```")[0] for part in text.split("```bash\n")[1:] if "staging/prepare.py" in part.split("```")[0]]
        tools = self.base / "tools"
        tools.mkdir()
        log = self.base / "log"
        for name, code in (("python3", '[ "$STEP" != prepare ]'), ("docker", 'case " $* " in *" $STEP "*) exit 1;; esac')):
            (tools / name).write_text(f'#!/bin/sh\necho "{name} ${{ZINA_RUNTIME-unset}} $*" >> "$LOG"\n{code}\n')
            (tools / name).chmod(0o755)
        for step, calls in (("prepare", 1), ("build", 2), ("run", 3), ("none", 4)):
            log.unlink(missing_ok=True)
            result = subprocess.run(["bash", "-c", block], cwd=self.base, capture_output=True, text=True, env={
                **os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "STEP": step, "LOG": str(log),
                "ZINA_RUNTIME": "/another/stand"})
            lines = log.read_text().splitlines()
            self.assertEqual((len(lines), result.returncode == 0), (calls, step == "none"), lines)
            self.assertTrue(all(line.startswith("docker unset ") for line in lines[1:]), lines)

    def test_committed_link_is_kept_as_a_link(self):
        (self.repo / "demo_web/link.js").symlink_to("app.js")
        self.commit()
        self.prepared()
        self.assertTrue((self.stand / "context/demo_web/link.js").is_symlink())
        self.assertEqual(self.context(), COMMITTED | {"demo_web/link.js"})

    def test_foreign_folders_are_refused(self):
        own = self.work / "project"
        own.mkdir(mode=0o755)
        (own / ".env").write_text("OWN=1\n")
        self.refused(own)
        no_settings = self.work / "photos"
        no_settings.mkdir()
        (no_settings / "photo.jpg").write_text("photo")
        self.refused(no_settings)
        a_file = self.work / "file"
        a_file.write_text("text")
        self.refused(a_file)

    def test_unreadable_folder_is_refused(self):
        folder = self.work / "closed"
        folder.mkdir()
        (folder / ".env").write_text("OWN=1\n")
        folder.chmod(0o300)
        try:
            result = self.prepare(folder)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(folder.stat().st_mode & 0o777, 0o300)
        finally:
            folder.chmod(0o700)
        self.assertEqual({path.name: path.read_text() for path in folder.iterdir()}, {".env": "OWN=1\n"})

    def test_hard_links_are_refused(self):
        for name in (".env", "tls/dev.key", "tls/dev.crt"):
            with self.subTest(name):
                self.prepared()
                target = self.stand / name
                outside = self.work / "outside"
                outside.write_bytes(target.read_bytes())  # even with the right first line
                outside.chmod(0o644)
                target.unlink()
                os.link(outside, target)
                self.refused(self.stand)
                target.unlink()
                outside.unlink()
                shutil.rmtree(self.stand)

    def test_hard_linked_settings_of_a_foreign_folder_are_refused(self):
        outside = self.work / "outside.env"
        outside.write_text("# Neuroday Web synthetic stand\nOWN=1\n")
        self.stand.mkdir()
        os.link(outside, self.stand / ".env")
        self.refused(self.stand)

    def test_symbolic_links_inside_are_refused(self):
        outside = self.work / "outside"
        outside.mkdir(mode=0o755)
        (outside / "file").write_text("mine")
        for name in (".env", "data", "tls", "mail", "context", "tls/dev.key", "tls/dev.crt"):
            with self.subTest(name):
                self.prepared()
                target = self.stand / name
                shutil.rmtree(target) if target.is_dir() else target.unlink()
                target.symlink_to(outside if target.suffix == "" and name != ".env" else outside / "file")
                self.refused(self.stand)
                shutil.rmtree(self.stand)

    def test_unexpected_types_are_refused(self):
        self.prepared()
        (self.stand / "mail").rmdir()
        (self.stand / "mail").write_text("a file")
        self.refused(self.stand)
        (self.stand / "mail").unlink()
        (self.stand / ".env").unlink()
        os.mkfifo(self.stand / ".env")
        result = self.prepare(self.stand)  # must not wait for a writer
        self.assertEqual(result.returncode, 1)

    def test_half_of_a_certificate_pair_is_refused(self):
        self.prepared()
        (self.stand / "tls/dev.crt").unlink()
        self.refused(self.stand)

    def test_links_in_the_path_are_refused(self):
        self.prepared()
        real = self.work / "real"
        (real / "inner").mkdir(parents=True)
        (self.work / "link").symlink_to(real)
        (self.work / "stand-link").symlink_to(self.stand)
        for path in ("link", "link/inner", "link/new", "link/inner/new", "stand-link"):
            self.refused(self.work / path)
            self.refused(f"{self.work / path}/")

    def test_folder_open_to_everyone_is_refused(self):
        shared = self.work / "shared"
        shared.mkdir()
        shared.chmod(0o777)
        self.refused(shared / "stand")
        shared.chmod(0o1777)  # like /tmp: only the owner can rename an entry
        self.prepared(shared / "stand")

    def module(self):
        spec = importlib.util.spec_from_file_location("prepare", ROOT / "staging/prepare.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_settings_are_replaced_and_never_written_in_place(self):
        self.prepared()
        settings = self.stand / ".env"
        with settings.open("a") as file:
            file.write("# previous\n")
        previous = settings.read_text()
        with settings.open() as reader:
            self.prepared()
            self.assertEqual(reader.read(), previous)
        self.assertNotIn("# previous", settings.read_text())
        module, current = self.module(), settings.read_text()
        folder = os.open(self.stand, os.O_RDONLY)
        try:
            with mock.patch.object(module.os, "replace", side_effect=OSError), self.assertRaises(OSError):
                module.write_settings("/other", folder)
        finally:
            os.close(folder)
        self.assertEqual(settings.read_text(), current)
        self.assertEqual([path.name for path in self.stand.glob(".env*")], [".env"])

    def test_entries_of_another_user_are_refused(self):
        self.prepared()
        module = self.module()
        folder = os.open(self.stand, os.O_RDONLY)
        self.addCleanup(os.close, folder)
        with mock.patch.object(module.os, "getuid", return_value=os.getuid() + 1):
            for name, directory in ((".env", False), ("data", True)):
                with self.assertRaises(module.Refused):
                    module.open_own(name, folder, directory=directory)

    def test_folder_of_another_user_in_the_path_is_refused(self):
        module = self.module()
        os.close(module.open_parent(str(self.work / "stand")))
        with mock.patch.object(module.os, "getuid", return_value=os.getuid() + 1), \
                self.assertRaisesRegex(module.Refused, "Other users can replace"):
            module.open_parent(str(self.work / "stand"))

    def test_folder_open_to_a_shared_group_is_refused(self):
        module = self.module()
        shared = self.work / "shared"
        shared.mkdir()
        shared.chmod(0o775)
        with mock.patch.object(module, "private_group", return_value=False), self.assertRaises(module.Refused):
            module.open_parent(str(shared / "stand"))
        with mock.patch.object(module, "private_group", return_value=True):
            os.close(module.open_parent(str(shared / "stand")))
        user, group = mock.Mock(pw_gid=7, pw_name="anna"), mock.Mock(gr_name="anna", gr_mem=[])
        others = [user, mock.Mock(pw_gid=9, pw_name="boris")]
        with mock.patch.object(module.pwd, "getpwuid", return_value=user), \
                mock.patch.object(module.pwd, "getpwall", return_value=others), \
                mock.patch.object(module.grp, "getgrgid", return_value=group):
            self.assertTrue(module.private_group(7))
            self.assertFalse(module.private_group(8))
            others[1].pw_gid = 7  # the main group of another user: not listed as a member
            self.assertFalse(module.private_group(7))
            others.pop()
            group.gr_mem = ["boris"]
            self.assertFalse(module.private_group(7))
            group.gr_mem, group.gr_name = [], "staff"
            self.assertFalse(module.private_group(7))

    def test_unclear_paths_are_refused(self):
        self.prepared()
        for path in ("", "relative", "/", f"{self.stand}/", f"{self.stand}//", f"{self.work}/./stand",
                     f"{self.work}/other/../stand", f"/{self.stand}", self.work / "missing" / "stand",
                     *(self.work / name for name in ("a:b", "a$b", "a #b", "a\nZINA_UID=0", "a'b", 'a"b', "a`b",
                                                     "a\\b", "a\tb", "a "))):
            self.refused(path)
        self.refused(self.stand, "second")

    def test_openssl_failure_leaves_a_folder_that_can_be_prepared_again(self):
        tools = self.base / "tools"
        tools.mkdir()
        (tools / "openssl").write_text("#!/bin/sh\nexit 1\n")
        (tools / "openssl").chmod(0o755)
        self.assertEqual(self.prepare(self.stand, PATH=f"{tools}:{os.environ['PATH']}").returncode, 1)
        self.assertEqual(list((self.stand / "tls").iterdir()), [])
        self.prepared()


if __name__ == "__main__":
    unittest.main()
