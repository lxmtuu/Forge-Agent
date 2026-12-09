"""worktree.merge must not report a failure for a merge that was applied in full.

When the parent workspace changed a file in another place than the sub-agent did, Git applies the
patch and the file holds both changes. It then cannot equal the work folder, and that alone is no
reason to answer ``ok: False`` (pull request #15, point 1 of the review). Where the parent did not
change a path, the result must still equal the work folder byte for byte.
"""
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import checkpoints, config, worktree

BASE = b"".join(b"line %02d\n" % number for number in range(1, 31))


def sub_change(data: bytes) -> bytes:
    return data.replace(b"line 03", b"line 03 SUB")


def parent_change(data: bytes) -> bytes:
    return data.replace(b"line 27", b"line 27 PARENT")


@unittest.skipUnless(shutil.which("git"), "Git required")
class MergeWhereTheParentChanged(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        # A Git configuration of our own, so the machine's settings cannot change the result.
        self.gitconfig = self.root / "gitconfig"
        self.gitconfig.write_text("")
        env = patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(self.gitconfig),
                                      "GIT_CONFIG_NOSYSTEM": "1"})
        env.start()
        self.addCleanup(env.stop)
        data = self.root / "data"
        wsdir = data / "workspaces"
        wsdir.mkdir(parents=True)
        (data / "sessions").mkdir()
        cfg = patch.multiple(config, DATA_DIR=data, WORKSPACES_DIR=wsdir,
                             SESSIONS_DIR=data / "sessions", CONFIG_FILE=data / "config.json")
        cfg.start()
        self.addCleanup(cfg.stop)

    async def _world(self, files: dict, before_make=None):
        """A parent workspace with a snapshot, and the work folder of a sub-agent made from it."""
        ws = self.root / "ws"
        ws.mkdir()
        for name, data in files.items():
            (ws / name).write_bytes(data)
        self.assertIsNotNone(await checkpoints.snapshot("parent", ws, "base"))
        if before_make:
            before_make(ws)
        return ws, Path(await worktree.make("parent", "sub"))

    async def _merge(self, ws):
        return await worktree.merge("sub", "parent", "parent", ws)

    async def test_parent_changed_another_line_after_the_work_folder_was_made(self):
        ws, wt = await self._world({"long.txt": BASE})
        (wt / "long.txt").write_bytes(sub_change(BASE))
        (ws / "long.txt").write_bytes(parent_change(BASE))
        result = await self._merge(ws)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["files"], 1)
        self.assertEqual((ws / "long.txt").read_bytes(), parent_change(sub_change(BASE)))

    async def test_parent_changed_one_of_two_files_of_the_patch(self):
        ws, wt = await self._world({"long.txt": BASE, "other.txt": b"one\ntwo\n"})
        (wt / "long.txt").write_bytes(sub_change(BASE))
        (wt / "other.txt").write_bytes(b"one\nchanged\n")
        (ws / "long.txt").write_bytes(parent_change(BASE))
        result = await self._merge(ws)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["files"], 2)
        self.assertEqual((ws / "long.txt").read_bytes(), parent_change(sub_change(BASE)))
        self.assertEqual((ws / "other.txt").read_bytes(), b"one\nchanged\n")

    async def test_parent_changed_the_file_after_its_last_snapshot_and_before_the_work_folder(self):
        """The order of the product: a tool's snapshot is taken before the tool changes a file."""
        ws, wt = await self._world(
            {"long.txt": BASE}, before_make=lambda ws: (ws / "long.txt").write_bytes(parent_change(BASE)))
        self.assertEqual((wt / "long.txt").read_bytes(), BASE)  # the work folder is the snapshot
        (wt / "long.txt").write_bytes(sub_change(BASE))
        result = await self._merge(ws)
        self.assertTrue(result["ok"], result)
        self.assertEqual((ws / "long.txt").read_bytes(), parent_change(sub_change(BASE)))

    async def test_line_endings_stay_as_they_are_where_the_parent_changed_the_file(self):
        self.gitconfig.write_text("[core]\n\tautocrlf = true\n")
        crlf = BASE.replace(b"\n", b"\r\n")
        mixed = BASE[:150].replace(b"\n", b"\r\n") + BASE[150:]
        files = {"lf.txt": BASE, "crlf.txt": crlf, "mixed.txt": mixed}
        ws, wt = await self._world(files)
        for name, data in files.items():
            (wt / name).write_bytes(sub_change(data))
            (ws / name).write_bytes(parent_change(data))
        result = await self._merge(ws)
        self.assertTrue(result["ok"], result)
        for name, data in files.items():
            self.assertEqual((ws / name).read_bytes(), parent_change(sub_change(data)), name)

    async def test_renamed_file_that_the_parent_changed(self):
        ws, wt = await self._world({"long.txt": BASE})
        (wt / "long.txt").unlink()
        (wt / "moved.txt").write_bytes(sub_change(BASE))
        (ws / "long.txt").write_bytes(parent_change(BASE))
        result = await self._merge(ws)
        self.assertTrue(result["ok"], result)
        self.assertFalse((ws / "long.txt").exists())
        self.assertEqual((ws / "moved.txt").read_bytes(), parent_change(sub_change(BASE)))

    async def test_copied_file_whose_source_the_parent_changed(self):
        self.gitconfig.write_text("[diff]\n\trenames = copies\n")
        ws, wt = await self._world({"long.txt": BASE})
        (wt / "long.txt").write_bytes(sub_change(BASE))
        (wt / "copy.txt").write_bytes(BASE.replace(b"line 10", b"line 10 COPY"))
        (ws / "long.txt").write_bytes(parent_change(BASE))
        result = await self._merge(ws)
        # The merge has staged the work folder, so the paths of its patch can be listed now.
        self.assertIn(("copy.txt", "long.txt"), await worktree._patch_paths(wt, "sub"),
                      "Git did not report the new file as a copy, so this test did not test one")
        self.assertTrue(result["ok"], result)
        self.assertEqual((ws / "long.txt").read_bytes(), parent_change(sub_change(BASE)))
        self.assertEqual((ws / "copy.txt").read_bytes(),
                         parent_change(BASE.replace(b"line 10", b"line 10 COPY")))

    @unittest.skipIf(os.name == "nt", "the execute bit is not kept on Windows")
    async def test_mode_change_alone_where_the_parent_changed_the_content(self):
        ws, wt = await self._world({"run.sh": BASE})
        os.chmod(wt / "run.sh", 0o755)
        (ws / "run.sh").write_bytes(parent_change(BASE))
        result = await self._merge(ws)
        self.assertTrue(result["ok"], result)
        self.assertEqual((ws / "run.sh").read_bytes(), parent_change(BASE))
        self.assertTrue(os.stat(ws / "run.sh").st_mode & 0o100)

    async def test_same_line_changed_by_both_is_a_failure_and_nothing_is_applied(self):
        ws, wt = await self._world({"long.txt": BASE, "other.txt": b"one\ntwo\n"})
        (wt / "long.txt").write_bytes(sub_change(BASE))
        (wt / "other.txt").write_bytes(b"one\nchanged\n")
        parent = BASE.replace(b"line 03", b"line 03 PARENT")
        (ws / "long.txt").write_bytes(parent)
        result = await self._merge(ws)
        self.assertFalse(result["ok"], result)
        self.assertEqual((ws / "long.txt").read_bytes(), parent)
        self.assertEqual((ws / "other.txt").read_bytes(), b"one\ntwo\n")

    async def test_an_apply_that_writes_nothing_is_reported_where_the_parent_changed_the_file(self):
        ws, wt = await self._world({"long.txt": BASE})
        (wt / "long.txt").write_bytes(sub_change(BASE))
        (ws / "long.txt").write_bytes(parent_change(BASE))
        real = worktree._run_binary_git

        async def skip_apply(git, args, env, **kw):
            if "apply" in args:  # Git's "Skipped patch" case: exit 0, nothing written
                return 0, b"", b""
            return await real(git, args, env, **kw)

        with patch.object(worktree, "_run_binary_git", skip_apply):
            result = await self._merge(ws)
        self.assertFalse(result["ok"], result)
        self.assertEqual((ws / "long.txt").read_bytes(), parent_change(BASE))

    async def test_an_inexact_file_is_reported_although_the_parent_changed_another_file(self):
        """The looser comparison holds only for the paths that the parent itself had changed."""
        ws, wt = await self._world({"long.txt": BASE, "other.txt": b"one\ntwo\n"})
        (wt / "long.txt").write_bytes(sub_change(BASE))
        (wt / "other.txt").write_bytes(b"one\nchanged\n")
        (ws / "long.txt").write_bytes(parent_change(BASE))
        real = worktree._run_binary_git

        async def apply_then_convert(git, args, env, **kw):
            answer = await real(git, args, env, **kw)
            if "apply" in args:  # as a line-ending conversion would leave the file
                (ws / "other.txt").write_bytes(b"one\r\nchanged\r\n")
            return answer

        with patch.object(worktree, "_run_binary_git", apply_then_convert):
            result = await self._merge(ws)
        self.assertFalse(result["ok"], result)
        self.assertIn("(1 ", result["message"])

    async def test_nothing_is_applied_when_the_state_before_cannot_be_read(self):
        ws, wt = await self._world({"long.txt": BASE})
        (wt / "long.txt").write_bytes(sub_change(BASE))
        real = worktree._run_binary_git
        seen = []

        async def no_ls_tree(git, args, env, **kw):
            seen.append("apply" in args)
            if "ls-tree" in args:
                return 1, b"", b"fatal"
            return await real(git, args, env, **kw)

        with patch.object(worktree, "_run_binary_git", no_ls_tree):
            result = await self._merge(ws)
        self.assertFalse(result["ok"], result)
        self.assertNotIn(True, seen, "git apply ran although the state before was unknown")
        self.assertEqual((ws / "long.txt").read_bytes(), BASE)

    async def test_a_repository_that_lost_the_exact_rule_gets_it_back_before_the_apply(self):
        """A repository made before the rule existed: with core.autocrlf the apply would convert."""
        self.gitconfig.write_text("[core]\n\tautocrlf = true\n")
        ws, wt = await self._world({"lf.txt": b"one\ntwo\n"})
        rule = worktree._repo("parent") / "info" / "attributes"
        rule.unlink()
        (wt / "lf.txt").write_bytes(b"one\nchanged\n")
        result = await self._merge(ws)
        self.assertTrue(result["ok"], result)
        self.assertEqual((ws / "lf.txt").read_bytes(), b"one\nchanged\n")
        self.assertEqual(rule.read_text(encoding="utf-8"), checkpoints.EXACT_ATTRIBUTES)


if __name__ == "__main__":
    unittest.main()
