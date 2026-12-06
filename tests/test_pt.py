"""Agent type selection and herdr messaging in pt.py. Runs without herdr."""

import contextlib
import importlib.util
import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPT = Path(__file__).resolve().parent.parent / "skills/project-team/scripts/pt.py"
spec = importlib.util.spec_from_file_location("pt", SCRIPT)
pt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pt)
spawn_impl = pt.spawn


def processes(*comms):
    """A fake `ps`: comms[0] is this process, each following one its parent."""
    chain = iter(comms)

    def run(cmd, **kwargs):
        comm = next(chain, None)
        out = f"100 {comm}\n" if comm else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    return run


class CallerType(unittest.TestCase):
    def detect(self, env, *comms):
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(pt, "run", processes(*comms)):
            return pt.caller_type()

    def test_environment_marker(self):
        self.assertEqual(self.detect({"OPENCODE": "1"}), "opencode")
        self.assertEqual(self.detect({"CLAUDECODE": "1"}), "claude-code")
        self.assertEqual(self.detect({"CLAUDE_CODE_SESSION_ID": "x"}), "claude-code")
        self.assertEqual(self.detect({"ANTIGRAVITY_SOURCE_METADATA": "x"}), "antigravity")

    def test_parent_process(self):
        for comm, expected in (("opencode", "opencode"), ("claude", "claude-code"), ("agy", "antigravity")):
            self.assertEqual(self.detect({}, "python3", "bash", comm), expected)

    def test_nearest_parent_decides_between_inherited_markers(self):
        env = {"OPENCODE": "1", "CLAUDECODE": "1"}
        self.assertEqual(self.detect(env, "python3", "bash", "opencode", "bash", "claude"), "opencode")
        self.assertEqual(self.detect(env, "python3", "bash", "claude", "bash", "opencode"), "claude-code")

    def test_several_markers_without_a_known_parent(self):
        env = {"ANTIGRAVITY_SOURCE_METADATA": "x", "CLAUDECODE": "1"}
        self.assertEqual(self.detect(env, "python3"), "antigravity")

    def test_pt_agent_type_overrides_detection(self):
        self.assertEqual(self.detect({"PT_AGENT_TYPE": "antigravity", "OPENCODE": "1"}), "antigravity")

    def test_unknown_caller(self):
        self.assertEqual(self.detect({}, "python3", "bash"), "claude-code")


class Launch(unittest.TestCase):
    """pt commands with herdr faked."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.task = self.root / "task.md"
        self.task.write_text("do it\n")
        self.spawned = []
        self.commands = []
        self.created_panes = {}
        patches = [
            mock.patch.dict(os.environ, {"OPENCODE": "1", "HERDR_PANE_ID": "p0"}, clear=True),
            mock.patch.object(pt, "project_root", return_value=self.root),
            mock.patch.object(pt, "require_all"),
            mock.patch.object(pt, "require_herdr"),
            mock.patch.object(pt, "is_git", return_value=False),
            mock.patch.object(pt, "herdr", side_effect=self.fake_herdr),
            mock.patch.object(pt, "run", side_effect=self.fake_run),
            mock.patch.object(pt, "spawn", side_effect=self.fake_spawn),
            mock.patch.object(pt, "labeled", side_effect=self.fake_labeled),
            mock.patch.object(pt, "pm_pane", return_value={"pane_id": "p0"}),
            mock.patch.object(pt, "worker_anchor", return_value=("p1", "v")),
            mock.patch.object(pt, "equalize_columns"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def fake_run(self, cmd, **kwargs):
        self.commands.append([str(c) for c in cmd])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def fake_spawn(self, root, name, agent_type, *args):
        self.spawned.append((name, agent_type))
        label = f"{pt.team_name(root)}:{name}"
        self.created_panes[label] = {
            "pane_id": f"spawned-{name}", "cwd": str(self.root), "label": label,
        }

    def fake_labeled(self, label, root=None, pane_list=None):
        return self.created_panes.get(label)

    def fake_herdr(self, *args):
        if args[:2] == ("pane", "get"):
            label = next((name for name, pane in self.created_panes.items()
                          if pane["pane_id"] == args[2]), "")
            return {"pane": {
                "pane_id": args[2], "cwd": str(self.root), "label": label,
            }}
        if args[:2] == ("workspace", "create"):
            return {"workspace": {"workspace_id": "w1"}, "root_pane": {"pane_id": "p1"}}
        if args[:2] == ("pane", "split"):
            return {"pane": {"pane_id": "dashboard", "cwd": str(self.root)}}
        if args[:2] == ("pane", "rename"):
            self.created_panes[args[3]] = {
                "pane_id": args[2], "cwd": str(self.root), "label": args[3],
            }
        return {}

    def pt(self, *argv):
        with mock.patch.object(sys, "argv", ["pt.py", *argv]), contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            pt.main()

    def check_group_and_worker(self, expected, *options):
        self.pt("group-create", "abc", "--mission", "m", "--goal", "g", "--task-file", str(self.task), *options)
        self.pt("worker", "abc", "impl", "--task-file", str(self.task), *options)
        self.assertEqual(self.spawned, [("abc-leader", expected), ("abc-wk-impl", expected)])
        members = pt.load_group(self.root, "abc")["members"]
        self.assertEqual({n: m["type"] for n, m in members.items()}, dict(self.spawned))

class LaunchedType(Launch):
    """Under an OpenCode parent, what is spawned or joined is what is recorded."""

    def test_default_is_opencode(self):
        self.check_group_and_worker("opencode")

    def test_explicit_type_wins(self):
        for agent_type in ("claude-code", "antigravity"):
            with self.subTest(agent_type):
                self.setUp()
                self.check_group_and_worker(agent_type, "--type", agent_type)

    def test_explicit_opencode_under_another_parent(self):
        os.environ.pop("OPENCODE")
        os.environ["CLAUDECODE"] = "1"
        self.check_group_and_worker("opencode", "--type", "opencode")

    def test_explicit_type_wins_over_pt_agent_type(self):
        os.environ["PT_AGENT_TYPE"] = "antigravity"
        self.check_group_and_worker("claude-code", "--type", "claude-code")

    def test_init_and_pmo(self):
        for options, expected in (((), "opencode"), (("--type", "claude-code"), "claude-code")):
            with self.subTest(expected):
                self.commands.clear()
                self.spawned.clear()
                self.created_panes.clear()
                self.pt("init", *options)
                self.assertIn(f"{pt.team_name(self.root)}:pm", self.created_panes)
                self.pt("pmo", *options)
                self.assertEqual(self.spawned, [("pmo", expected)])


class RoleClaims(Launch):
    def test_group_create_refuses_an_existing_leader_pane(self):
        label = f"{pt.team_name(self.root)}:abc-leader"
        self.created_panes[label] = {"pane_id": "old-leader", "cwd": str(self.root), "label": label}
        with self.assertRaises(SystemExit):
            self.pt("group-create", "abc", "--mission", "m", "--goal", "g", "--task-file", str(self.task))
        self.assertEqual(self.spawned, [])
        self.assertFalse(pt.group_path(self.root, "abc").exists())

    def test_worker_refuses_an_existing_role_pane(self):
        self.pt("group-create", "abc", "--mission", "m", "--goal", "g", "--task-file", str(self.task))
        label = f"{pt.team_name(self.root)}:abc-wk-impl"
        self.created_panes[label] = {"pane_id": "old-worker", "cwd": str(self.root), "label": label}
        with self.assertRaises(SystemExit):
            self.pt("worker", "abc", "impl", "--task-file", str(self.task))
        self.assertEqual(self.spawned, [("abc-leader", "opencode")])


class OpenCodeModel(Launch):
    """OpenCode's interactive CLI uses its configured default model."""

    def test_explicit_model_is_ignored_and_not_recorded(self):
        self.pt(
            "group-create", "abc", "--mission", "m", "--goal", "g",
            "--task-file", str(self.task), "--model", "opencode-go/gpt-6-luna",
        )
        self.pt(
            "worker", "abc", "impl", "--task-file", str(self.task),
            "--model", "opencode-go/gpt-6-luna",
        )
        members = pt.load_group(self.root, "abc")["members"]
        self.assertEqual({name: member["model"] for name, member in members.items()}, {
            "abc-leader": "", "abc-wk-impl": "",
        })

    def run_spawn(self, agent_type, model):
        commands = []

        def fake_herdr(*args):
            if args[:2] == ("pane", "split"):
                return {"pane": {"pane_id": "p9", "cwd": str(self.root)}}
            return {}

        def fake_run(cmd, **kwargs):
            commands.append([str(part) for part in cmd])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(pt, "herdr", side_effect=fake_herdr), mock.patch.object(
            pt, "run", side_effect=fake_run
        ):
            spawn_impl(
                self.root, "abc-leader", agent_type, self.root, "p0", "v",
                model, "boot",
            )
        return commands

    def test_spawn_omits_model_flag_for_opencode(self):
        commands = self.run_spawn("opencode", "opencode-go/gpt-6-luna")
        start = next(c for c in commands if c[:3] == ["herdr", "agent", "start"])
        self.assertNotIn("--model", start)

    def test_spawn_keeps_model_flag_for_other_clis(self):
        commands = self.run_spawn("claude-code", "claude-sonnet")
        start = next(c for c in commands if c[:3] == ["herdr", "agent", "start"])
        self.assertIn("--model", start)
        self.assertIn("claude-sonnet", start)
        # --pane is a herdr option; the model flag is passed through to the CLI after --.
        self.assertLess(start.index("--pane"), start.index("--"))
        self.assertLess(start.index("--"), start.index("--model"))

    def test_spawn_sends_the_boot_prompt_through_herdr(self):
        commands = self.run_spawn("opencode", None)
        prompt = next(c for c in commands if c[:3] == ["herdr", "agent", "prompt"])
        self.assertEqual(prompt[3], "p9")
        self.assertEqual(prompt[4], "boot")


class PaneRoles(unittest.TestCase):
    def test_project_root_at_resolves_git_worktree(self):
        git_dir = subprocess.CompletedProcess([], 0, "/workspace/project/.git\n", "")
        with mock.patch.object(pt, "git", return_value=git_dir):
            self.assertEqual(pt.project_root_at("/workspace/project/.project-team-wt/abc/main"), Path("/workspace/project"))

    def test_role_labels_match_member_names(self):
        self.assertEqual(pt.role_label("team", "pm"), "team:pm")
        self.assertEqual(pt.role_label("team", "leader", "abc"), "team:abc-leader")
        self.assertEqual(pt.role_label("team", "wk-impl", "abc"), "team:abc-wk-impl")
        self.assertEqual(pt.group_member_label("team", "abc", "abc-leader"), "team:abc-leader")
        self.assertEqual(pt.group_member_label("team", "abc", "abc-wk-impl"), "team:abc-wk-impl")
        self.assertIsNone(pt.group_member_label("team", "abc", "other-leader"))
        self.assertEqual(pt.member_label("team", "pm"), "team:pm")
        self.assertEqual(pt.member_label("team", "abc-leader"), "team:abc-leader")
        self.assertEqual(pt.member_label("team", "abc-wk-impl"), "team:abc-wk-impl")
        self.assertIsNone(pt.member_label("team", "other"))

    def test_lookup_is_exact(self):
        pane_list = [
            {"pane_id": "p1", "label": "team:abc-leader-old", "cwd": "/project"},
            {"pane_id": "p2", "label": "team:abc-leader", "cwd": "/project"},
        ]
        with mock.patch.object(pt, "pane_project_root", return_value=Path("/project")):
            self.assertEqual(pt.labeled("team:abc-leader", Path("/project"), pane_list)["pane_id"], "p2")

    def test_lookup_fails_on_duplicate_exact_labels(self):
        pane_list = [
            {"pane_id": "p1", "label": "team:pm", "cwd": "/one"},
            {"pane_id": "p2", "label": "team:pm", "cwd": "/two"},
        ]
        with mock.patch.object(pt, "panes", return_value=pane_list), self.assertRaisesRegex(
            pt.Fail, "multiple Herdr panes"
        ):
            pt.labeled("team:pm")

    def test_lookup_fails_on_duplicate_labels_in_one_project(self):
        pane_list = [
            {"pane_id": "p1", "label": "team:pm", "cwd": "/project/a"},
            {"pane_id": "p2", "label": "team:pm", "cwd": "/project/b"},
        ]
        with mock.patch.object(pt, "pane_project_root", return_value=Path("/project")), self.assertRaisesRegex(
            pt.Fail, "multiple panes named"
        ):
            pt.labeled("team:pm", Path("/project"), pane_list)

    def test_lookup_fails_on_project_root_mismatch(self):
        pane_list = [{"pane_id": "p1", "label": "team:pm", "cwd": "/wrong"}]
        with mock.patch.object(pt, "pane_project_root", return_value=Path("/wrong")), self.assertRaisesRegex(
            pt.Fail, "none belongs to project /expected"
        ):
            pt.labeled("team:pm", Path("/expected"), pane_list)

    def test_lookup_uses_project_root_to_ignore_stale_foreign_label(self):
        pane_list = [
            {"pane_id": "stale", "label": "team:pm", "cwd": "/other-project"},
            {"pane_id": "current", "label": "team:pm", "cwd": "/expected"},
        ]

        def pane_root(pane, label):
            return Path(pane["cwd"])

        with mock.patch.object(pt, "pane_project_root", side_effect=pane_root):
            pane = pt.labeled("team:pm", Path("/expected"), pane_list)
        self.assertEqual(pane["pane_id"], "current")

    def test_role_claim_lock_rejects_concurrent_claim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with pt.role_lock(root, "team:abc-leader"):
                with self.assertRaisesRegex(pt.Fail, "already being claimed"):
                    with pt.role_lock(root, "team:abc-leader"):
                        pass

    def test_group_lock_serializes_concurrent_state_updates(self):
        import threading, time as _time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pt.groups_dir(root).mkdir(parents=True, exist_ok=True)
            state = {
                "group": "abc", "mission": "m", "status": "working", "created": pt.now(),
                "goals": [], "note": "", "waiting_on_user": "", "members": {
                    "abc-leader": {"type": "opencode", "dir": str(root), "model": "", "active": True, "since": pt.now()},
                },
                "workdir": str(root), "branch": "", "reports": [],
            }
            pt.save_group(root, state)

            barrier = threading.Barrier(2)
            errors = []

            def add_member(name):
                try:
                    barrier.wait(timeout=2)
                    with pt.group_lock(root, "abc"):
                        current = pt.load_group(root, "abc")
                        current["members"][name] = {
                            "type": "opencode", "dir": str(root), "model": "", "active": True, "since": pt.now(),
                        }
                        # Widen the window so a missing lock would lose one update.
                        _time.sleep(0.2)
                        pt.save_group(root, current)
                except Exception as e:
                    errors.append(e)

            t1 = threading.Thread(target=add_member, args=("abc-wk-a",))
            t2 = threading.Thread(target=add_member, args=("abc-wk-b",))
            t1.start(); t2.start()
            t1.join(timeout=5); t2.join(timeout=5)

            self.assertEqual(errors, [])
            final = pt.load_group(root, "abc")
            self.assertEqual(
                sorted(final["members"]),
                ["abc-leader", "abc-wk-a", "abc-wk-b"],
            )


class OtherKind(Launch):
    """Types outside TYPES are started only when herdr lists the kind."""

    def test_defined_by_herdr(self):
        with mock.patch.object(pt, "herdr_kind_list", return_value={"pi"}):
            self.check_group_and_worker("pi", "--type", "pi")

    def test_without_kind_nothing_is_created(self):
        with mock.patch.object(pt, "herdr_kind_list", return_value={"pi"}):
            for argv in (
                ("init",),
                ("pmo",),
                ("group-create", "abc", "--mission", "m", "--goal", "g", "--task-file", str(self.task)),
            ):
                for name in ("unknown", "../x"):
                    with self.subTest(command=argv[0], type=name), self.assertRaises(SystemExit):
                        self.pt(*argv, "--type", name)
        self.assertEqual(self.spawned, [])
        self.assertFalse(pt.group_path(self.root, "abc").exists())
        self.assertFalse((self.root / ".project-team").exists())
        self.assertFalse([c for c in self.commands if c[0] != "bash"])


class UnsavedWork(unittest.TestCase):
    def test_untracked_files_count_as_unsaved_work(self):
        state = {"members": {"abc-leader": {"dir": str(SCRIPT.parent)}}}

        def dirty(status):
            with mock.patch.object(pt, "is_git", return_value=True), mock.patch.object(
                    pt, "git", return_value=subprocess.CompletedProcess([], 0, status, "")):
                return pt.dirty_dirs(state)

        self.assertEqual(dirty(""), [])
        self.assertEqual(dirty("?? any-file.md\n"), [str(SCRIPT.parent)])


class Messaging(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_send_message_uses_herdr_agent_prompt(self):
        pane = {"pane_id": "p9", "label": "team:abc-leader", "cwd": str(self.root)}
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append([str(part) for part in cmd])
            return subprocess.CompletedProcess(cmd, 0, "", "")

        with mock.patch.object(pt, "labeled", return_value=pane), mock.patch.object(
            pt, "run", side_effect=fake_run
        ):
            pt.send_message(self.root, "abc-leader", "body", "pm")

        self.assertEqual(calls, [["herdr", "agent", "prompt", "p9", "from: pm\nbody"]])

    def test_send_message_fails_without_a_pane(self):
        with mock.patch.object(pt, "labeled", return_value=None), self.assertRaisesRegex(
            pt.Fail, "there is no abc-leader pane"
        ):
            pt.send_message(self.root, "abc-leader", "body", "pm")

    def test_sender_name_comes_from_the_pane_label(self):
        pane = {"pane": {"pane_id": "p9", "label": f"{pt.team_name(self.root)}:abc-wk-impl"}}
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "p9"}), mock.patch.object(
            pt, "herdr", return_value=pane
        ):
            self.assertEqual(pt.sender_name(self.root), "abc-wk-impl")


if __name__ == "__main__":
    unittest.main()
