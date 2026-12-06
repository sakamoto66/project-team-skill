#!/usr/bin/env python3
"""project-team operations: herdr layout and messages, group state, dashboard.

Run `pt.py <command> -h` for options. Needs herdr, git and python 3.9+; `init` checks them.
"""

import argparse
import contextlib
import fcntl
import hashlib
import importlib.util
import json
import os
import re
import shlex
import select
import shutil
import signal
import subprocess
import sys
import time
import unicodedata
from datetime import datetime
from pathlib import Path

HOME = Path.home()
WT_HOME = Path(os.environ.get("PT_WT_HOME") or HOME / ".project-team-wt")
SCRIPT = Path(__file__).resolve()
SKILL_DIR = SCRIPT.parent.parent

TYPES = ("claude-code", "antigravity", "opencode")
# project-team type -> kind accepted by `herdr agent start`.
HERRDR_KINDS = {"claude-code": "claude", "antigravity": "agy", "opencode": "opencode"}
GROUP_STATES = ("planning", "working", "review", "waiting_user", "done", "aborted", "closed")
FINISHED = ("done", "aborted", "closed")
ROW_WIDTH = 3
STALL_SECONDS = 600


class Fail(Exception):
    pass


def run(cmd, check=True, env=None, cwd=None, stdin=None):
    p = subprocess.run(
        [str(c) for c in cmd], capture_output=True, text=True, env=env, cwd=cwd, input=stdin
    )
    if check and p.returncode != 0:
        raise Fail(f"{shlex.join(str(c) for c in cmd)}\n{(p.stderr or p.stdout).strip()}")
    return p


def herdr(*args):
    out = run(["herdr", *args]).stdout.strip()
    return json.loads(out)["result"] if out.startswith("{") else out


def require_herdr():
    if os.environ.get("HERDR_ENV") != "1" or not os.environ.get("HERDR_PANE_ID"):
        raise Fail("run this inside a herdr pane (HERDR_ENV=1 is required)")


# ---------- requirements ----------

MIN_PYTHON = (3, 9)


def check_requirements():
    """(missing, warnings): what stops project-team from running, and what only limits some of its work."""
    missing, warnings = [], []
    if sys.version_info < MIN_PYTHON:
        missing.append("python %d.%d or later is required" % MIN_PYTHON)
    if not shutil.which("herdr"):
        missing.append("herdr: the `herdr` command is not on PATH")
    elif os.environ.get("HERDR_ENV") != "1" or not os.environ.get("HERDR_PANE_ID"):
        missing.append("herdr: run this inside a herdr pane (HERDR_ENV=1 is required)")
    elif run(["herdr", "pane", "list"], check=False).returncode != 0:
        missing.append("herdr: `herdr pane list` failed; check that herdr is running")
    if not shutil.which("git"):
        missing.append("git: the `git` command is not on PATH")
    for command, effect in (
        ("gh", "no pull requests or GitHub issues"),
        ("flock", "heavy jobs of several groups cannot be serialized"),
    ):
        if not shutil.which(command):
            warnings.append(f"`{command}` is not on PATH: {effect}")
    return missing, warnings


def require_all():
    missing, warnings = check_requirements()
    if missing:
        raise Fail("missing requirements:\n" + "\n".join(f"- {m}" for m in missing))
    for warning in warnings:
        print(f"warning: {warning}")


# ---------- project ----------


def git(args, cwd, check=True):
    return run(["git", *args], check=check, cwd=cwd)


def is_git(path):
    return git(["rev-parse", "--git-dir"], path, check=False).returncode == 0


def project_root_at(path):
    """Resolve the canonical project root for a pane cwd, including Git worktrees."""
    cwd = Path(path).resolve()
    p = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd, check=False)
    if p.returncode == 0:
        common = Path(p.stdout.strip())
        if common.name == ".git":
            return common.parent
    for d in (cwd, *cwd.parents):
        if d != HOME and (d / ".project-team").is_dir():
            return d
    return cwd


def project_root():
    """Main checkout (also from a worktree); outside git, the nearest .project-team."""
    if os.environ.get("PT_ROOT"):
        return Path(os.environ["PT_ROOT"]).resolve()
    return project_root_at(Path.cwd())


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "project"


def team_name(root):
    digest = hashlib.sha1(str(root).encode()).hexdigest()[:4]
    return f"pt-{slug(root.name)[:24]}-{digest}"


def data_dir(root):
    return root / ".project-team"


def groups_dir(root):
    return data_dir(root) / "pmo" / "groups"


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def group_path(root, g):
    return groups_dir(root) / f"{g}.json"


def load_group(root, g):
    path = group_path(root, g)
    if not path.exists():
        raise Fail(f"group {g} does not exist")
    return json.loads(path.read_text())


def save_group(root, state):
    state["updated"] = now()
    path = group_path(root, state["group"])
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def all_groups(root):
    return [json.loads(p.read_text()) for p in sorted(groups_dir(root).glob("*.json"))]


# ---------- panes ----------


def panes():
    return herdr("pane", "list")["panes"]


def role_label(team, role, group=None):
    """Herdr pane label: <team>:<role> or <team>:<group>-<role>."""
    return f"{team}:{group}-{role}" if group else f"{team}:{role}"


def group_member_label(team, group, member_name):
    if member_name == f"{group}-leader":
        return role_label(team, "leader", group)
    prefix = f"{group}-wk-"
    if member_name.startswith(prefix):
        return role_label(team, f"wk-{member_name[len(prefix):]}", group)
    return None


def member_label(team, member_name):
    """Pane label for a member name such as pm, pmo, abc-leader or abc-wk-impl."""
    if member_name in ("pm", "pmo"):
        return role_label(team, member_name)
    match = re.fullmatch(r"([a-z]{3})-(leader|wk-.+)", member_name)
    return group_member_label(team, match.group(1), member_name) if match else None


@contextlib.contextmanager
def role_lock(root, label):
    """Serialize claims for one logical team/group role across pt processes."""
    lock_dir = data_dir(root) / "pmo" / "role-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_name = hashlib.sha256(label.encode("utf-8")).hexdigest() + ".lock"
    lock_path = lock_dir / lock_name
    lock_file = lock_path.open("a")
    try:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as e:
            raise Fail(f"role {label!r} is already being claimed by another pt process") from e
        yield
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        finally:
            lock_file.close()


@contextlib.contextmanager
def group_lock(root, group):
    """Serialize updates to one group's state across pt processes."""
    lock_dir = data_dir(root) / "pmo" / "group-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    lock_name = hashlib.sha256(group.encode("utf-8")).hexdigest() + ".lock"
    lock_path = lock_dir / lock_name
    with lock_path.open("a") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        yield


def pane_project_root(pane, label):
    cwd = pane.get("cwd")
    if not cwd:
        raise Fail(f"pane {pane.get('pane_id', '?')} named {label!r} has no cwd to verify its project")
    try:
        return project_root_at(cwd)
    except (OSError, ValueError) as e:
        raise Fail(f"could not verify project root for pane {pane.get('pane_id', '?')} named {label!r}: {e}") from e


def labeled(label, root=None, pane_list=None):
    matches = [p for p in (pane_list if pane_list is not None else panes()) if p.get("label") == label]
    if root is None:
        if len(matches) > 1:
            details = ", ".join(
                f"{p.get('pane_id', '?')} (cwd={p.get('cwd', 'unknown')})" for p in matches
            )
            raise Fail(f"multiple Herdr panes are named {label!r}: {details}")
        return matches[0] if matches else None

    expected = Path(root).resolve()
    valid, invalid = [], []
    for pane in matches:
        actual = pane_project_root(pane, label)
        (valid if actual == expected else invalid).append((pane, actual))
    if len(valid) > 1:
        details = ", ".join(
            f"{p.get('pane_id', '?')} (cwd={p.get('cwd', 'unknown')})" for p, _ in valid
        )
        raise Fail(f"multiple panes named {label!r} belong to project {expected}: {details}")
    if valid:
        return valid[0][0]
    if invalid:
        details = ", ".join(
            f"{p.get('pane_id', '?')} belongs to {actual}" for p, actual in invalid
        )
        raise Fail(f"pane label {label!r} exists, but none belongs to project {expected}: {details}")
    return None


def layout(pane_id):
    return herdr("pane", "layout", "--pane", pane_id)["layout"]


# ---------- agents ----------


def caller_type():
    if os.environ.get("PT_AGENT_TYPE"):
        return os.environ["PT_AGENT_TYPE"]
    marked = [
        agent_type
        for agent_type, names in (
            ("antigravity", ("ANTIGRAVITY_SOURCE_METADATA",)),
            ("claude-code", ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID")),
            ("opencode", ("OPENCODE",)),
        )
        if any(os.environ.get(n) for n in names)
    ]
    if len(marked) == 1:
        return marked[0]
    # No marker, or several: a CLI started from another CLI inherits its variables,
    # so the nearest parent process decides.
    pid = os.getpid()
    for _ in range(10):
        out = run(["ps", "-o", "ppid=,comm=", "-p", pid], check=False).stdout.split(None, 1)
        if len(out) != 2:
            break
        comm = out[1].strip()
        if comm.startswith(("agy", "antigravity")):
            return "antigravity"
        if comm.startswith("claude"):
            return "claude-code"
        if comm.startswith("opencode"):
            return "opencode"
        pid = int(out[0])
        if pid <= 1:
            break
    return marked[0] if marked else "claude-code"


def herdr_kind_list():
    """Kinds accepted by `herdr agent start`, read from the installed CLI."""
    p = run(["herdr", "agent"], check=False)
    text = p.stdout + p.stderr
    line = next((l for l in text.splitlines() if "kinds:" in l), "")
    return set(re.findall(r"[a-z0-9]+", line.split("kinds:", 1)[1])) if line else set()


def launch_type(requested):
    """The type to launch: --type, else the caller's. Fails before anything is created."""
    agent_type = requested or caller_type()
    if agent_type in TYPES:
        return agent_type
    valid = re.fullmatch(r"[a-z0-9][a-z0-9-]*", agent_type)
    if valid and agent_type in herdr_kind_list():
        print(f"warning: {agent_type} is not verified with project-team", file=sys.stderr)
        return agent_type
    raise Fail(
        f"herdr has no agent kind that can start {agent_type!r}. Nothing was started.\n"
        f"Use {', '.join(TYPES)}, or another kind listed by `herdr agent`."
    )


def launch_model(agent_type, requested):
    """OpenCode's interactive CLI uses its configured default, not a --model flag."""
    if agent_type == "opencode":
        if requested:
            print("warning: --model is ignored for OpenCode; using its default model", file=sys.stderr)
        return None
    return requested


def trust_antigravity(root, project):
    """Add a worktree made by this script to agy's trusted list, only if its repo already is."""
    if not project.is_relative_to(WT_HOME):
        return
    app = Path(os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or HOME / ".gemini/antigravity-cli")
    path = app / "settings.json"
    if not path.exists():
        return
    settings = json.loads(path.read_text())
    trusted = settings.get("trustedWorkspaces", [])
    if str(root) not in trusted or str(project) in trusted:
        return
    settings["trustedWorkspaces"] = trusted + [str(project)]
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2) + "\n")
    tmp.chmod(0o600)
    tmp.replace(path)


def herdr_agent_name(root, name):
    """Herdr agent name: [a-z][a-z0-9_-]{0,31}, unique within the project team."""
    base = re.sub(r"[^a-z0-9_-]+", "-", f"pt-{team_name(root)[-4:]}-{name}".lower()).strip("-_")
    return (base or "pt-agent")[:32].rstrip("-_")


def spawn(root, name, agent_type, project, anchor, split, model, prompt):
    """Create a pane, start the member's CLI in it and send the boot prompt."""
    team = team_name(root)
    label = member_label(team, name)
    if not label:
        raise Fail(f"{name} is not a valid member role")
    if agent_type == "antigravity":
        trust_antigravity(root, project)
    direction = "down" if split == "v" else "right"
    agent_name = herdr_agent_name(root, name)
    args = []
    if model and agent_type != "opencode":
        args = ["--", "--model", str(model)]
    pane_id = None
    try:
        pane_id = herdr(
            "pane", "split", anchor, "--direction", direction, "--no-focus", "--cwd", str(project)
        )["pane"]["pane_id"]
        herdr("pane", "rename", pane_id, label)
        cmd = [
            "herdr", "agent", "start", agent_name,
            "--kind", HERRDR_KINDS.get(agent_type, agent_type), "--pane", pane_id, *args,
        ]
        p = run(cmd, check=False)
        sys.stderr.write(p.stderr)
        sys.stdout.write(p.stdout)
        if p.returncode != 0:
            raise Fail(f"could not start {name} (herdr agent start exit {p.returncode})")
        p = run(["herdr", "agent", "prompt", pane_id, prompt], check=False)
        sys.stderr.write(p.stderr)
        sys.stdout.write(p.stdout)
        if p.returncode != 0:
            raise Fail(
                f"started {name}, but could not send the boot prompt "
                f"(herdr agent prompt exit {p.returncode})"
            )
    except Exception:
        if pane_id:
            with contextlib.suppress(Fail, json.JSONDecodeError, KeyError, TypeError):
                herdr("pane", "close", pane_id)
        raise


def boot_prompt(root, name, role, task):
    # Quoted only when a path needs it (spaces, for example).
    skill, procedure, script = (
        shlex.quote(str(p)) for p in (SKILL_DIR / "SKILL.md", SKILL_DIR / "references" / f"{role}.md", SCRIPT)
    )
    return (
        f"Read {skill} and {procedure}, "
        f"then act as {name} of project-team.\n"
        "Write messages and reports in the user's language.\n"
        f"team={team_name(root)} root={root} pt={script}\n"
        f"{task}"
    )


def read_task(path):
    return Path(path).read_text().strip() if path else ""


# pm writes this file when the user declines the check of the project's working rules.
METHODS_OFF = "methods-hint-off"


def methods_hints(root):
    """What pm should do about the project's instruction files; empty when the user declined."""
    if (data_dir(root) / "pmo" / METHODS_OFF).exists():
        return []
    root = Path(root)
    claude = [p.read_text(errors="replace") for n in ("CLAUDE.md", ".claude/CLAUDE.md") if (p := root / n).is_file()]
    hints = ["check that the project's instructions have rules to investigate, implement, test and review"]
    if (root / "AGENTS.md").is_file() and claude and not any(re.search(r"@(\.{1,2}/)?AGENTS\.md\b", c) for c in claude):
        hints.append("CLAUDE.md does not import AGENTS.md, so Claude Code may not read AGENTS.md. Tell the user")
    return hints


# ---------- commands ----------


def cmd_init(args):
    # Before anything is created, and with everything that is missing listed at once.
    require_all()
    agent_type = launch_type(args.type)
    root = project_root()
    team = team_name(root)
    (data_dir(root) / "pmo" / "groups").mkdir(parents=True, exist_ok=True)
    label = role_label(team, "pm")
    with role_lock(root, label):
        pane = herdr("pane", "get", os.environ["HERDR_PANE_ID"])["pane"]
        if pane_project_root(pane, label) != root:
            raise Fail(f"the current pane does not belong to this project root ({root}); pm was not joined")
        existing = labeled(label, root)
        if existing and existing["pane_id"] != pane["pane_id"]:
            raise Fail(f"pm role {label!r} is already assigned to pane {existing['pane_id']}")
        if is_git(root):
            exclude = Path(
                git(["rev-parse", "--path-format=absolute", "--git-path", "info/exclude"], root)
                .stdout.strip()
            )
            text = exclude.read_text() if exclude.exists() else ""
            if ".project-team/" not in text.splitlines():
                exclude.parent.mkdir(parents=True, exist_ok=True)
                exclude.write_text(text.rstrip("\n") + ("\n" if text else "") + ".project-team/\n")
        herdr("pane", "rename", pane["pane_id"], label)
    print(f"team={team}\nroot={root}\ntype={agent_type}\npt={shlex.quote(str(SCRIPT))}")
    print("next: place pmo and the dashboard with `pt pmo`")
    for hint in methods_hints(root):
        print(f"methods: {hint} (see references/pm.md)")


def pm_pane(root, team):
    """Resolve this project's unique pm pane, or label this verified caller pane."""
    label = role_label(team, "pm")
    with role_lock(root, label):
        pm = labeled(label, root)
        if pm:
            return pm
        if not groups_dir(root).is_dir():
            raise Fail("there is no pm pane. Run `pt.py init` first")
        pane = herdr("pane", "get", os.environ["HERDR_PANE_ID"])["pane"]
        if pane_project_root(pane, label) != Path(root).resolve():
            raise Fail(f"the current pane does not belong to this project root ({root}); it cannot be labeled pm")
        old = pane.get("label") or ""
        # A caller already labeled as any pm/pmo/dashboard/group role cannot be claimed as pm.
        _, colon, role = old.rpartition(":")
        if old.startswith(f"{team}:") or (colon and re.fullmatch(r"pmo|dashboard|[a-z]{3}-(leader|wk-.+)", role)):
            raise Fail(f"there is no pm pane, and this pane belongs to another role ({old}). Run `pt.py pmo` in pm's pane")
        herdr("pane", "rename", pane["pane_id"], label)
        print(f"labeled this pane {label}" + (f" (it was {old})" if old else ""))
        return pane


def cmd_pmo(args):
    require_herdr()
    root = project_root()
    team = team_name(root)
    pm = pm_pane(root, team)
    pmo_label = role_label(team, "pmo")
    pmo = labeled(pmo_label, root)
    agent_type = None
    model = None
    if not pmo:
        agent_type = launch_type(args.type)
        model = launch_model(agent_type, args.model)
    with role_lock(root, pmo_label):
        pmo = labeled(pmo_label, root)
        if not pmo:
            if agent_type is None:
                agent_type = launch_type(args.type)
                model = launch_model(agent_type, args.model)
            spawn(
                root, "pmo", agent_type, root, pm["pane_id"], "h", model,
                boot_prompt(root, "pmo", "pmo", read_task(args.task_file)),
            )
            pmo = labeled(pmo_label, root)
        if not pmo:
            raise Fail(f"pmo pane {pmo_label!r} was not created or could not be verified")
        dashboard_label = role_label(team, "dashboard")
        if not labeled(dashboard_label, root):
            pane_id = herdr(
                "pane", "split", pmo["pane_id"], "--direction", "down", "--no-focus", "--cwd", str(root)
            )["pane"]["pane_id"]
            herdr("pane", "rename", pane_id, dashboard_label)
            pane = herdr("pane", "get", pane_id)["pane"]
            if pane_project_root(pane, dashboard_label) != Path(root).resolve():
                raise Fail(f"new dashboard pane {pane_id} does not belong to project root {root}")
            labeled(dashboard_label, root)
            command = f"PT_ROOT={shlex.quote(str(root))} python3 {shlex.quote(str(SCRIPT))} dashboard --watch"
            herdr("pane", "run", pane_id, command)
    print("placed pmo and the dashboard")


def check_group_name(g):
    if not re.fullmatch(r"[a-z]{3}", g) or g == "pmo":
        raise Fail("a group name is 3 lowercase letters (pmo is reserved)")


def make_worktree(root, rel, branch, base):
    path = WT_HOME / f"{root.name}-{team_name(root)[-4:]}" / rel
    if path.exists():
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = git(["rev-parse", "--verify", "--quiet", f"refs/heads/{branch}"], root, check=False)
    if exists.returncode == 0:
        git(["worktree", "add", path, branch], root)
    else:
        git(["worktree", "add", "-b", branch, path, base], root)
    return path


def cmd_group_create(args):
    require_herdr()
    root = project_root()
    team = team_name(root)
    g = args.group
    check_group_name(g)
    task = read_task(args.task_file)
    if not task:
        raise Fail("the request in --task-file is empty")
    agent_type = launch_type(args.type)
    model = launch_model(agent_type, args.model)
    name = f"{g}-leader"
    label = role_label(team, "leader", g)
    with role_lock(root, label):
        with group_lock(root, g):
            if group_path(root, g).exists():
                raise Fail(f"group name {g} is already used. Choose another name")
            if labeled(label, root):
                raise Fail(f"leader role {label!r} already has a pane; resolve it before creating this group")
            state = {
                "group": g, "mission": args.mission, "status": "planning", "created": now(),
                "goals": [{"text": t, "done": False} for t in args.goal],
                "note": "", "waiting_on_user": "", "members": {},
                "workdir": str(root), "branch": "", "reports": [],
            }
            if is_git(root) and not args.no_worktree:
                branch = f"pt/{g}/main"
                state["workdir"] = str(make_worktree(root, f"{g}/main", branch, args.base))
                state["branch"] = branch
            workdir = Path(state["workdir"])
            ws = herdr("workspace", "create", "--label", f"{g}: {args.mission}"[:60], "--cwd", str(workdir),
                       "--no-focus")
            state["workspace"] = ws["workspace"]["workspace_id"]
            root_pane = ws["root_pane"]["pane_id"]
            state["members"][name] = member(agent_type, workdir, model, root)
            save_group(root, state)
        try:
            spawn(root, name, agent_type, workdir, root_pane, "v", model,
                  boot_prompt(root, name, "leader", f"group={g}\n{task}"))
        except Fail:
            with group_lock(root, g):
                herdr("workspace", "close", state["workspace"])
                group_path(root, g).unlink(missing_ok=True)
            raise
        leader = labeled(label, root)
        if not leader:
            raise Fail(f"leader pane {label!r} was not created or could not be verified")
        if leader["pane_id"] != root_pane:
            herdr("pane", "close", root_pane)
        print(f"group={g} workspace={state['workspace']} leader={name} workdir={workdir}")


def member(agent_type, project, model, root):
    return {
        "type": agent_type, "dir": str(project), "model": model or "",
        "active": True, "since": now(),
    }


def worker_anchor(root, g, state):
    """Where the next worker goes: three columns under the leader, then stack them."""
    team = team_name(root)
    leader_pane = labeled(role_label(team, "leader", g), root)
    if not leader_pane:
        raise Fail(f"there is no {g}-leader pane")
    leader = leader_pane["pane_id"]
    ids = set()
    for name, member_state in state["members"].items():
        label = group_member_label(team, g, name)
        if member_state.get("active") and label and "-wk-" in name:
            worker_pane = labeled(label, root)
            if worker_pane:
                ids.add(worker_pane["pane_id"])
    if not ids:
        return leader, "v"
    rects = [(p["rect"], p["pane_id"]) for p in layout(leader)["panes"] if p["pane_id"] in ids]
    if not rects:
        return leader, "v"
    columns = {}
    for rect, pane in sorted(rects, key=lambda r: (r[0]["x"], r[0]["y"])):
        columns.setdefault(rect["x"], []).append(pane)
    if len(columns) < ROW_WIDTH:
        return columns[max(columns)][0], "h"
    shortest = min(sorted(columns), key=lambda x: len(columns[x]))
    return columns[shortest][-1], "v"


def equalize_columns(root, g):
    """Give the worker columns equal widths while they are still a single row."""
    team = team_name(root)
    leader_pane = labeled(role_label(team, "leader", g), root)
    if not leader_pane:
        return
    leader = leader_pane["pane_id"]
    state = load_group(root, g)
    ids = set()
    for name, member_state in state["members"].items():
        label = group_member_label(team, g, name)
        if member_state.get("active") and label and "-wk-" in name:
            worker_pane = labeled(label, root)
            if worker_pane:
                ids.add(worker_pane["pane_id"])
    rects = sorted(
        (p for p in layout(leader)["panes"] if p["pane_id"] in ids),
        key=lambda p: p["rect"]["x"],
    )
    if len({p["rect"]["y"] for p in rects}) != 1:
        return
    for i in range(len(rects) - 1):
        r = rects[i]["rect"]
        ratio = next(
            (s["ratio"] for s in layout(leader)["splits"]
             if s["direction"] == "right" and s["rect"]["x"] == r["x"]
             and s["rect"]["y"] == r["y"] and s["rect"]["width"] > r["width"]),
            None,
        )
        if ratio is None:
            continue
        delta = 1 / (len(rects) - i) - ratio
        if abs(delta) < 0.0001:
            continue
        pane = rects[i + 1]["pane_id"] if delta < 0 else rects[i]["pane_id"]
        herdr("pane", "resize", "--pane", pane, "--direction", "left" if delta < 0 else "right",
              "--amount", f"{abs(delta):.4f}")


def cmd_worker(args):
    require_herdr()
    root = project_root()
    g = args.group
    if not re.fullmatch(r"[a-z0-9]+(-[0-9]+)?", args.role):
        raise Fail("a role is lowercase letters and digits (number the same role -1, -2)")
    name = f"{g}-wk-{args.role}"
    task = read_task(args.task_file)
    if not task:
        raise Fail("the request in --task-file is empty")
    label = role_label(team_name(root), f"wk-{args.role}", g)
    with role_lock(root, label):
        with group_lock(root, g):
            state = load_group(root, g)
            if state["status"] in FINISHED:
                raise Fail(f"group {g} is {state['status']}")
            if state["members"].get(name, {}).get("active"):
                raise Fail(f"{name} is already running. Add a number suffix")
            if labeled(label, root):
                raise Fail(f"worker role {label!r} already has a pane; release it before starting another")
            agent_type = launch_type(args.type)
            model = launch_model(agent_type, args.model)
            workdir = Path(state["workdir"])
            extra = f"group={g}\n"
            if args.worktree:
                if not state["branch"]:
                    raise Fail("this group does not use a worktree")
                branch = f"pt/{g}/{args.role}"
                workdir = make_worktree(root, f"{g}/{args.role}", branch, state["branch"])
                extra += f"branch={branch} (merge into {state['branch']})\n"
            anchor, split = worker_anchor(root, g, state)
        spawn(root, name, agent_type, workdir, anchor, split, model,
              boot_prompt(root, name, "worker", extra + task))
        with group_lock(root, g):
            state = load_group(root, g)
            state["members"][name] = member(agent_type, workdir, model, root)
            save_group(root, state)
        # A non-unique or unverified label must not be used as an anchor later.
        labeled(label, root)
        try:
            equalize_columns(root, g)
        except Fail as e:
            print(f"warning: could not adjust the widths: {e}", file=sys.stderr)
        print(f"worker={name} workdir={workdir}")


def despawn(root, sender, name, force):
    """Close the member's pane. Without force, refuse to stop a working or blocked agent."""
    label = member_label(team_name(root), name)
    if not label:
        return False
    pane = labeled(label, root)
    if not pane:
        return True
    if not force and pane.get("agent_status") in ("working", "blocked"):
        return False
    herdr("pane", "close", pane["pane_id"])
    return True


def cmd_release(args):
    root = project_root()
    name = f"{args.group}-wk-{args.role}"
    label = group_member_label(team_name(root), args.group, name)
    if not label:
        raise Fail(f"{name} is not a valid member role")
    with role_lock(root, label):
        with group_lock(root, args.group):
            state = load_group(root, args.group)
            if name not in state["members"]:
                raise Fail(f"{name} is not a member")
        ok = despawn(root, f"{args.group}-leader", name, args.force)
        if not ok and labeled(label, root):
            raise Fail(f"could not stop {name}. Check that it is idle; use --force if needed")
        with group_lock(root, args.group):
            state = load_group(root, args.group)
            state["members"][name]["active"] = False
            save_group(root, state)
    print(f"stopped {name} (the worktree and branch remain)")


def dirty_dirs(state):
    dirty = []
    for d in sorted({m["dir"] for m in state["members"].values()}):
        if not Path(d).is_dir() or not is_git(d):
            continue
        lines = git(["status", "--porcelain", "--untracked-files=all"], d).stdout.splitlines()
        if any(l[3:] for l in lines):
            dirty.append(d)
    return dirty


def cmd_close(args):
    require_herdr()
    root = project_root()
    with group_lock(root, args.group):
        state = load_group(root, args.group)
        if not args.force:
            if state["status"] not in FINISHED:
                raise Fail(f"status is {state['status']}. Set it to done or aborted before closing")
            # A shared workdir (no worktree) holds the user's own changes too.
            dirty = dirty_dirs(state) if state["branch"] else []
            if dirty:
                raise Fail("there are uncommitted changes:\n" + "\n".join(dirty))
    left = []
    # Workers first, the leader last.
    with group_lock(root, args.group):
        state = load_group(root, args.group)
        names = sorted(state["members"], key=lambda n: n.endswith("-leader"))
    for name in names:
        with group_lock(root, args.group):
            state = load_group(root, args.group)
            active = state["members"].get(name, {}).get("active")
        if not active:
            continue
        label = group_member_label(team_name(root), args.group, name)
        if not label:
            left.append(name)
            continue
        with role_lock(root, label):
            # A member whose pane is already gone cannot block the close.
            if despawn(root, "pm", name, True) or not labeled(label, root):
                with group_lock(root, args.group):
                    state = load_group(root, args.group)
                    if name in state["members"]:
                        state["members"][name]["active"] = False
                        save_group(root, state)
            else:
                left.append(name)
    if left:
        raise Fail("members that cannot be stopped: " + ", ".join(left))
    with group_lock(root, args.group):
        state = load_group(root, args.group)
        ws = state.get("workspace")
    if ws and any(w["workspace_id"] == ws for w in herdr("workspace", "list")["workspaces"]):
        herdr("workspace", "close", ws)
    with group_lock(root, args.group):
        state = load_group(root, args.group)
        state["status"] = "closed"
        save_group(root, state)
    print(f"closed {args.group} (the worktrees and branches remain)")


def cmd_state(args):
    root = project_root()
    with group_lock(root, args.group):
        state = load_group(root, args.group)
        if args.status:
            state["status"] = args.status
        if args.goal_add:
            state["goals"] += [{"text": t, "done": False} for t in args.goal_add]
        for numbers, done in ((args.goal_done, True), (args.goal_undone, False)):
            for n in numbers or []:
                if not 1 <= n <= len(state["goals"]):
                    raise Fail(f"goal {n} does not exist")
                state["goals"][n - 1]["done"] = done
        if args.note is not None:
            state["note"] = args.note
        if args.waiting_user is not None:
            state["waiting_on_user"] = args.waiting_user
        if args.report:
            state["reports"].append(args.report)
        if args.status == "done":
            open_goals = [i for i, g in enumerate(state["goals"], 1) if not g["done"]]
            if open_goals or not state["goals"]:
                raise Fail(f"cannot set done. Unmet goals: {open_goals or 'no goals set'}")
        changed = any(
            v is not None
            for v in (args.status, args.goal_add, args.goal_done, args.goal_undone, args.note,
                      args.waiting_user, args.report)
        )
        if changed:
            save_group(root, state)
        print(json.dumps(state, ensure_ascii=False, indent=2))


def cmd_report_path(args):
    root = project_root()
    title = re.sub(r"[\\/\x00-\x1f\s]+", "-", args.title).strip("-.")[:60] or "report"
    t = datetime.now()
    day = data_dir(root) / t.strftime("%Y-%m-%d")
    day.mkdir(parents=True, exist_ok=True)
    stem = f"{t.strftime('%H%M')}-{args.group}-{title}"
    print(f"report={day / (stem + '.md')}\nattachments={day / stem}")


# ---------- issues ----------

# Problems outside the running missions. `pt issue` is the only writer of this file.
ISSUE_ICONS = {"open": "📝", "github": "🐙"}
CLOSE_REASONS = ("resolved", "dropped")
LOCAL_PATH = re.compile(r"/(?:home|Users|tmp|root|mnt|private|var/folders)/|~[/\\]|\b[A-Za-z]:[\\/]")
SECRET_WORD = re.compile(
    r"cookie|token|passw(?:or)?d|secret|api[_ -]?key|\u30af\u30c3\u30ad\u30fc|\u30c8\u30fc\u30af\u30f3|\u30d1\u30b9\u30ef\u30fc\u30c9|\u79d8\u5bc6\u9375",  # also Japanese: cookie, token, password, private key
    re.IGNORECASE,
)
ISSUE_URL = re.compile(r"https://[^/\s]+/[^/\s]+/[^/\s]+/issues/(\d+)")


def issues_path(root):
    return data_dir(root) / "pmo" / "issues.json"


def valid_issue(i):
    if not isinstance(i, dict) or not isinstance(i.get("id"), int):
        return False
    if not all(isinstance(i.get(k), str) for k in ("title", "detail", "from", "status")):
        return False
    if not {"github", "closed_reason", "closed_note"} <= i.keys():
        return False
    github = i["github"]
    if github is None:
        return i["status"] != "github"
    return isinstance(github, dict) and {"repo", "number", "url"} <= github.keys()


def load_issues(root):
    path = issues_path(root)
    if not path.exists():
        return {"next": 1, "issues": []}
    try:
        data = json.loads(path.read_text())
    except ValueError as e:
        raise Fail(f"cannot read {path}: {e}")
    if not (
        isinstance(data, dict)
        and isinstance(data.get("next"), int)
        and isinstance(data.get("issues"), list)
        and all(valid_issue(i) for i in data["issues"])
    ):
        raise Fail(f"{path} has the wrong shape")
    return data


@contextlib.contextmanager
def issues_lock(root):
    """Hold across load_issues .. save_issues; never across a gh call."""
    path = issues_path(root).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def save_issues(root, data):
    path = issues_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".tmp{os.getpid()}")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def issue_ref(number):
    """Local number for display. A bare #N would link to a GitHub issue or PR."""
    return f"PT-{number}"


def find_issue(data, number):
    issue = next((i for i in data["issues"] if i["id"] == number), None)
    if issue is None:
        raise Fail(f"issue {issue_ref(number)} does not exist")
    return issue


def one_line(text):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()


def gh(args, cwd, stdin=None):
    try:
        p = run(["gh", *args], check=False, cwd=cwd, stdin=stdin)
    except FileNotFoundError:
        raise Fail("gh was not found. Install the GitHub CLI and log in")
    if p.returncode != 0:
        raise Fail(
            f"gh {' '.join(args[:2])} failed "
            "(check the gh login and that this is a GitHub repository)\n"
            f"{(p.stderr or p.stdout).strip()}"
        )
    return p.stdout


def local_paths(root, text):
    """Local paths in the text; any of them stops the post."""
    reasons = []
    for path in (str(root), str(HOME)):
        if path != "/" and path in text:
            reasons.append(f"local path: {path}")
    reasons += [f"local path: {m}" for m in sorted(set(LOCAL_PATH.findall(text)))]
    return reasons


def cmd_issue_add(args):
    root = project_root()
    title = one_line(args.title)
    if not title:
        raise Fail("--title is empty")
    with issues_lock(root):
        data = load_issues(root)
        number, stamp = data["next"], now()
        data["next"] = number + 1
        data["issues"].append(
            {
                "id": number,
                "title": title,
                "detail": args.detail.strip(),
                "from": args.source,
                "status": "open",
                "created": stamp,
                "updated": stamp,
                "github": None,
                "closed_reason": None,
                "closed_note": "",
            }
        )
        save_issues(root, data)
    print(f"issue={issue_ref(number)}")


def cmd_issue_list(args):
    issues = load_issues(project_root())["issues"]
    if not args.all:
        issues = [i for i in issues if i["status"] in ISSUE_ICONS]
    if args.json:
        print(json.dumps(issues, ensure_ascii=False, indent=2))
        return
    if not issues:
        print("no issues")
    for i in issues:
        extra = [f"from={i['from']}"] if i["from"] else []
        if i["github"]:
            extra.append(i["github"]["url"])
        if i["status"] == "closed":
            extra.append(f"{i['closed_reason']} {i['closed_note']}".strip())
        suffix = f"  ({', '.join(extra)})" if extra else ""
        print(f"{issue_ref(i['id'])} {i['status']} {i['title']}{suffix}")


def close_issue(issue, reason, note=""):
    issue.update(status="closed", closed_reason=reason, closed_note=note, updated=now())


def cmd_issue_close(args):
    root = project_root()
    with issues_lock(root):
        data = load_issues(root)
        issue = find_issue(data, args.number)
        if issue["status"] == "closed":
            raise Fail(f"issue {issue_ref(args.number)} is closed")
        github = issue["github"]
        close_issue(issue, args.reason, one_line(args.note))
        save_issues(root, data)
    print(f"closed={issue_ref(args.number)} reason={args.reason}")
    if github:
        print(f"the GitHub issue was not closed: {github['url']}")


def cmd_issue_github(args):
    root = project_root()
    issue = find_issue(load_issues(root), args.number)
    if issue["status"] == "github":
        raise Fail(f"issue {issue_ref(args.number)} is already registered: {issue['github']['url']}")
    if issue["status"] != "open":
        raise Fail(f"issue {issue_ref(args.number)} is closed")
    title, body = issue["title"], issue["detail"] or issue["title"]
    text = f"{title}\n{body}"
    reasons = local_paths(root, text)
    if reasons:
        raise Fail(
            f"issue {issue_ref(args.number)} cannot be posted to GitHub. Rewrite the issue "
            "(close --reason dropped, then add)\n" + "\n".join(f"  {r}" for r in reasons)
        )
    repo = args.repo
    if not repo:
        out = gh(["repo", "view", "--json", "nameWithOwner"], root)
        try:
            repo = json.loads(out)["nameWithOwner"]
        except (ValueError, KeyError, TypeError):
            raise Fail("cannot determine the target repository. Pass --repo owner/name")
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
        raise Fail(f"--repo must have the form owner/name: {repo}")
    words = ", ".join(sorted(set(SECRET_WORD.findall(text))))
    warning = f"Caution: check that no secrets are included (matched words: {words})" if words else ""
    if not args.yes:
        print(f"repo: {repo}\ntitle: {title}\nbody:\n{body}\n---")
        if warning:
            print(warning)
        print(f"Not posted. To post: pt issue github {args.number} --repo {repo} --yes")
        return
    if warning:
        print(warning)
    out = gh(["issue", "create", "--repo", repo, "--title", title, "--body-file", "-"], root, body)
    match = ISSUE_URL.search(out)
    if not match:
        raise Fail(f"cannot read the issue URL. It may have been posted, so check GitHub\n{out}")
    # Read again: the list may have changed while gh was running.
    github = {"repo": repo, "number": int(match.group(1)), "url": match.group(0)}
    with issues_lock(root):
        data = load_issues(root)
        find_issue(data, args.number).update(status="github", github=github, updated=now())
        save_issues(root, data)
    print(f"issue={issue_ref(args.number)} github={github['url']}")


def cmd_issue_sync(args):
    root = project_root()
    targets = [i for i in load_issues(root)["issues"] if i["status"] == "github"]
    if not targets:
        print("no issues to check")
    failed = []
    for target in targets:
        number, github = target["id"], target["github"]
        label = f"{issue_ref(number)} {github['repo']}#{github['number']}"
        try:
            out = gh(["issue", "view", str(github["number"]), "--repo", github["repo"],
                      "--json", "state"], root)
            state = json.loads(out)["state"]
        except (Fail, ValueError, KeyError, TypeError) as e:
            print(f"warning: cannot check {label}: {e}", file=sys.stderr)
            failed.append(number)
            continue
        if state != "CLOSED":
            print(f"{label} {state}")
            continue
        with issues_lock(root):
            data = load_issues(root)
            issue = find_issue(data, number)
            if issue["status"] == "github":  # may have been closed by hand meanwhile
                close_issue(issue, "github_closed")
                save_issues(root, data)
        print(f"{label} CLOSED → removed from the list")
    if failed:
        raise Fail(f"some issues could not be checked: {', '.join(issue_ref(n) for n in failed)}")


def issue_section(root):
    """Dashboard lines for unresolved issues; reads the file only, never calls gh."""
    try:
        rows = []
        for i in load_issues(root)["issues"]:
            status = i["status"]
            if status not in ISSUE_ICONS:
                continue
            label = f"#{i['github']['number']}" if status == "github" else status
            rows.append((f"  {issue_ref(i['id'])} {ISSUE_ICONS[status]} {label}", str(i["title"])))
    except (Fail, OSError, KeyError, TypeError, AttributeError):
        return ["", "Cannot read the issue list: pmo/issues.json"]
    if not rows:
        return []
    widest = max(text_width(prefix) for prefix, _ in rows)
    lines = [f"{p}{' ' * (widest - text_width(p) + 3)}{title}" for p, title in rows]
    return ["", f"ISSUES {len(rows)}", *lines]


# ---------- dashboard ----------


def snapshot(root):
    """Join group state files with what herdr sees now."""
    team = team_name(root)
    pane_list = panes()
    rows, alerts = [], []
    for state in all_groups(root):
        if state["status"] == "closed":
            continue
        g = state["group"]
        members = {}
        for name, m in state["members"].items():
            if not m["active"]:
                continue
            label = group_member_label(team, g, name)
            if not label:
                members[name] = "blocked"
                alerts.append((g, name, f"unrecognized member role {name}"))
                continue
            try:
                pane = labeled(label, root, pane_list)
            except Fail as e:
                members[name] = "blocked"
                alerts.append((g, name, str(e)))
                continue
            members[name] = pane.get("agent_status", "unknown") if pane else "gone"
            if members[name] in ("blocked", "gone"):
                alerts.append((g, name, members[name]))
        if state["waiting_on_user"]:
            alerts.append((g, "user", state["waiting_on_user"]))
        rows.append((state, members))
    return rows, alerts


# East Asian Wide emoji only: no U+FE0F, no ambiguous width.
MEMBER_ICONS = {
    "idle": "💤",
    "working": "🔄",
    "done": "✅",
    "gone": "❌",
    "blocked": "⛔",
    "unknown": "❓",
}
GROUP_ICONS = {
    "planning": "📝",
    "working": "🔄",
    "review": "🔍",
    "waiting_user": "🙋",
    "done": "✅",
    "aborted": "🛑",
    "closed": "📦",
}


def char_widths(text):
    """Columns per character; errs wide so a line never overflows."""
    previous = 0
    for ch in text:
        if ch == "\ufe0f":  # turns a narrow symbol into a two-column emoji
            w = 1 if previous == 1 else 0
        elif unicodedata.category(ch) in ("Mn", "Me", "Cf"):
            w = 0
        else:
            w = 2 if unicodedata.east_asian_width(ch) in "WF" else 1
        yield ch, w
        previous = w


def text_width(text):
    return sum(w for _, w in char_widths(text))


def head(text, width):
    """Longest prefix that fits in width columns."""
    out, used = "", 0
    for ch, w in char_widths(text):
        used += w
        if used > width:
            break
        out += ch
    return out


def clip(text, width):
    text = re.sub(r"[\t\r\n]", " ", text)
    return text if text_width(text) <= width else head(text, width - 1) + "…"


def wrap(items, width, sep="   ", indent="  "):
    """Lay items out side by side, folding instead of cutting."""
    lines, line = [], ""
    for item in items:
        if line and text_width(line + sep + item) <= width:
            line += sep + item
            continue
        if line:
            lines.append(line)
        line = indent + item
        while text_width(line) > width:
            first = head(line, width)
            lines.append(first)
            line = indent + line[len(first):]
    return lines + [line] if line else lines


def indent_for(columns, width):
    """Narrow screens shrink the indent so wrap() keeps room for one wide character."""
    return " " * min(columns, width - 6)


def legend(width):
    """Member states, then the group states not already shown; first two columns aligned."""
    top = [f"{icon} {name}" for name, icon in MEMBER_ICONS.items()]
    # closed groups are not listed
    bottom = [f"{i} {n}" for n, i in GROUP_ICONS.items() if n not in MEMBER_ICONS and n != "closed"]
    for k, pair in enumerate(list(zip(top, bottom))[:2]):
        widest = max(map(text_width, pair))
        top[k], bottom[k] = (cell + " " * (widest - text_width(cell)) for cell in pair)
    title = "legend: "
    indent = indent_for(len(title), width)
    first = wrap(top, width, sep=" ", indent=indent)
    if len(indent) == len(title):
        first[0] = title + first[0][len(indent):]
    else:
        first.insert(0, title.strip())
    return first + wrap(bottom, width, sep=" ", indent=indent)


def fold_url(line, width):
    """The Report UI line within width: the label and the hint go to their own lines, the URL is never cut."""
    m = re.search(r"https?://\S+", line)
    if text_width(line) <= width or not m:
        return [clip(line, width)]
    lines = []
    for piece in (line[:m.start()].strip(), m.group(0), line[m.end():].strip()):
        if not piece:
            continue
        if lines and text_width(lines[-1] + " " + piece) <= width:
            lines[-1] += " " + piece
        else:
            lines.append(piece)
    # The URL may be wider than the pane: the terminal wraps it whole. The rest is clipped as before.
    return [l if m.group(0) in l else clip(l, width) for l in lines]


def render(rows, alerts, stalled, width, issues=(), ui_line=""):
    width = max(width, 8)  # wrap() needs room for the indent and one wide character
    top = [clip(f"project-team dashboard {now()}", width), *(fold_url(ui_line, width) if ui_line else [])]
    lines = legend(width)
    labels = {"blocked": "stopped at a permission or question prompt", "gone": "pane is missing"}
    if alerts or stalled:
        lines += ["", "■ Needs attention"]
        for g, who, what in alerts:
            text = f"Waiting for user decision: {what}" if who == "user" else f"{who}: {labels[what]}"
            lines.append(f"  [{g}] {text}")
        lines += [f"  [{g}] Stalled: all members idle for {STALL_SECONDS // 60}+ minutes" for g in sorted(stalled)]
    if not rows:
        lines += ["", "No active groups"]
    for state, members in rows:
        goals = state["goals"]
        done = sum(1 for g in goals if g["done"])
        status = GROUP_ICONS.get(state["status"], state["status"])
        lines.append("")
        lines.append(f"[{state['group']}] {status} GOAL {done}/{len(goals)} {state['mission']}")
        lines.append(f"      {state['updated']}")
        if state["note"]:
            lines.append(f"      {state['note']}")
        lines += wrap(
            [f"{MEMBER_ICONS.get(s, s)} {n.removeprefix(state['group'] + '-')}" for n, s in members.items()],
            width,
            indent=indent_for(9, width),
        )
    lines += issues
    return "\n".join(top + [clip(l, width) for l in lines])


def sender_name(root):
    """This pane's member name, taken from its project-team label."""
    pane_id = os.environ.get("HERDR_PANE_ID")
    if not pane_id:
        raise Fail("run this inside a herdr pane (HERDR_PANE_ID is required)")
    pane = herdr("pane", "get", pane_id)["pane"]
    label = pane.get("label") or ""
    prefix = f"{team_name(root)}:"
    if not label.startswith(prefix):
        raise Fail(f"this pane is not labeled as a project-team member ({label or 'no label'})")
    return label[len(prefix):]


def send_message(root, to, body, sender=None):
    """Deliver a message to a member's pane with `herdr agent prompt`."""
    team = team_name(root)
    label = member_label(team, to)
    if not label:
        raise Fail(f"{to!r} is not a member role")
    pane = labeled(label, root)
    if not pane:
        raise Fail(f"there is no {to} pane ({label}) in this project")
    text = f"from: {sender}\n{body}" if sender else body
    p = run(["herdr", "agent", "prompt", pane["pane_id"], text], check=False)
    if p.returncode != 0:
        detail = (p.stderr or p.stdout).strip()
        raise Fail(f"could not send to {to} ({pane['pane_id']}): {detail or f'exit {p.returncode}'}")


def cmd_send(args):
    root = project_root()
    if args.body_file:
        try:
            body = Path(args.body_file).read_text()
        except OSError as e:
            raise Fail(f"cannot read {args.body_file}: {e}")
    elif args.body is None or args.body == "-":
        body = sys.stdin.read()
    else:
        body = args.body
    if not body.strip():
        raise Fail("the message body is empty")
    sender = sender_name(root)
    send_message(root, args.to, body, sender)
    print(f"sent to {args.to}")


def notify(root, group, text):
    """Tell the user and prompt pm / the leader; an idle agent only reacts to a message."""
    run(["herdr", "notification", "show", f"project-team [{group}]", "--body", text,
         "--sound", "request"], check=False)
    team = team_name(root)
    body = f"[auto-monitor] [{group}] {text}\nOnly the user answers permission prompts and questions. Do not approve on their behalf."
    recipients = ["pm"]
    if not text.startswith(f"{group}-leader"):
        recipients.append(f"{group}-leader")
    sender = "pmo" if labeled(role_label(team, "pmo"), root) else "pm"
    for to in recipients:
        if to == sender:
            continue
        try:
            send_message(root, to, body, sender)
        except Fail as e:
            print(f"warning: {e}", file=sys.stderr)


def load_ui():
    """scripts/ui.py, loaded only by the commands that use it: a broken ui.py never stops the others."""
    spec = importlib.util.spec_from_file_location("pt_report_ui", SCRIPT.parent / "ui.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def start_report_ui(root):
    """(screen line, url) of the Report UI started for the dashboard; on failure the line says why."""
    try:
        server = load_ui().start(root)
    except Exception as e:  # the dashboard keeps running without it
        return f"Report UI: not started ({one_line(str(e)) or type(e).__name__})", None
    hint = "  (press o to open)" if sys.stdin.isatty() else ""
    return f"Report UI: {server.url}{hint}", server.url


@contextlib.contextmanager
def key_input(enabled):
    """Yield stdin's descriptor in cbreak mode (None when not a TTY); the terminal is restored on every exit."""
    if not enabled or not sys.stdin.isatty():
        yield None
        return
    import termios
    import tty

    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)

    def leave(signum, frame):
        raise SystemExit(128 + signum)

    previous = {sig: signal.signal(sig, leave) for sig in (signal.SIGTERM, signal.SIGHUP)}
    try:
        tty.setcbreak(fd)
        yield fd
    finally:
        with contextlib.suppress(termios.error, OSError):
            termios.tcsetattr(fd, termios.TCSADRAIN, saved)
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def pause(seconds, fd, url):
    """Sleep until the next refresh; `o` opens the Report UI meanwhile without shortening the wait."""
    end = time.monotonic() + seconds
    while fd is not None and (left := end - time.monotonic()) > 0:
        if not select.select([fd], [], [], left)[0]:
            continue
        typed = os.read(fd, 64)
        if not typed:
            break
        if url and set(typed) <= set(b"oO"):  # o itself, not part of an escape sequence such as ESC O A
            try:
                load_ui().open_browser(url)
                print(f"opening {url} in the browser", flush=True)
            except Exception as e:
                print(f"cannot open the browser: {one_line(str(e))}", flush=True)
    time.sleep(max(0.0, end - time.monotonic()))


def cmd_dashboard(args):
    require_herdr()
    root = project_root()
    ui_line, url = start_report_ui(root) if args.watch and not args.no_ui else ("", None)
    with key_input(url is not None) as keys:
        watch_dashboard(args, root, ui_line, keys, url)


def watch_dashboard(args, root, ui_line, keys, url):
    idle_since, sent = {}, set()
    while True:
        try:
            rows, alerts = snapshot(root)
            t = time.monotonic()
            stalled = set()
            for state, members in rows:
                g = state["group"]
                quiet = (
                    state["status"] in ("planning", "working", "review")
                    and not state["waiting_on_user"]
                    and members
                    and all(s in ("idle", "done") for s in members.values())
                )
                if not quiet:
                    idle_since.pop(g, None)
                elif t - idle_since.setdefault(g, t) >= STALL_SECONDS:
                    stalled.add(g)
            width = os.get_terminal_size().columns if sys.stdout.isatty() else 100
            screen = render(rows, alerts, stalled, width, issue_section(root), ui_line)
            if not args.watch:
                print(screen)
                return
            print("\033[H\033[2J" + screen, flush=True)
            current = {(g, f"{who}: {what}") for g, who, what in alerts if who != "user"}
            current |= {(g, "Stalled. Please check the status") for g in stalled}
            for g, text in sorted(current - sent):
                notify(root, g, text)
            sent = current
        except (Fail, json.JSONDecodeError) as e:
            if not args.watch:
                raise
            print(*filter(None, (ui_line, f"dashboard error: {e}")), sep="\n", flush=True)
        pause(args.interval, keys, url)


# ---------- report UI ----------


def cmd_ui(args):
    try:
        ui = load_ui()
    except Exception as e:
        raise Fail(f"cannot load ui.py: {e}")
    try:
        ui.serve_forever(project_root(), args.port)
    except ui.UIError as e:
        raise Fail(str(e))


def artifact_ui():
    try:
        return load_ui()
    except Exception as e:
        raise Fail(f"cannot load ui.py: {e}")


def cmd_artifact_add(args):
    root = project_root()
    if args.group:
        check_group_name(args.group)
        if not group_path(root, args.group).exists():
            raise Fail(f"group {args.group} does not exist")
    ui = artifact_ui()
    try:
        item = ui.add_artifact(root, args.path, args.title, args.group)
    except ui.UIError as e:
        raise Fail(str(e))
    print(f"artifact={item['id']} path={item['path']}")


def cmd_artifact_list(args):
    root = project_root()
    ui = artifact_ui()
    try:
        items = ui.load_artifacts(root)["artifacts"]
    except ui.UIError as e:
        raise Fail(str(e))
    if not items:
        print("no artifacts")
    for a in items:
        group = f" [{a.get('group')}]" if a.get("group") else ""
        missing = "" if os.path.exists(a["path"]) else "  (missing)"
        print(f"{a['id']} {a.get('title', '')}{group}  {a['path']}{missing}")


def cmd_artifact_remove(args):
    ui = artifact_ui()
    try:
        item = ui.remove_artifact(project_root(), args.number)
    except ui.UIError as e:
        raise Fail(str(e))
    print(f"removed artifact {item['id']} (the files are not touched)")


def main():
    parser = argparse.ArgumentParser(prog="pt.py", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name, func, help_text):
        p = sub.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func)
        return p

    type_help = f"{', '.join(TYPES)} or another kind listed by `herdr agent` (default: the caller's CLI)"

    def launch_options(p):
        p.add_argument("--type", help=type_help)
        p.add_argument(
            "--model",
            help="model ID for the launched CLI (ignored for OpenCode; it uses its default model)",
        )

    p = add("init", cmd_init, "pm: prepare the project")
    p.add_argument("--type", help=type_help)
    p = add("pmo", cmd_pmo, "pm: place pmo and the dashboard")
    launch_options(p)
    p.add_argument("--task-file")
    p = add("group-create", cmd_group_create, "pm: create a group (space and leader)")
    p.add_argument("group")
    p.add_argument("--mission", required=True, help="mission name")
    p.add_argument("--goal", action="append", required=True, help="goal, with how to verify it; repeatable")
    p.add_argument("--task-file", required=True)
    p.add_argument("--base", default="HEAD", help="start point of the group branch")
    p.add_argument("--no-worktree", action="store_true", help="mission that changes no code")
    launch_options(p)
    p = add("worker", cmd_worker, "leader: start a worker")
    p.add_argument("group")
    p.add_argument("role")
    p.add_argument("--task-file", required=True)
    p.add_argument("--worktree", action="store_true", help="own worktree for a worker that changes code")
    launch_options(p)
    p = add("release", cmd_release, "leader: stop a worker whose role is finished")
    p.add_argument("group")
    p.add_argument("role")
    p.add_argument("--force", action="store_true")
    p = add("close", cmd_close, "pm: close a group")
    p.add_argument("group")
    p.add_argument("--force", action="store_true", help="close even if unfinished or uncommitted")
    p = add("state", cmd_state, "show or update the group state")
    p.add_argument("group")
    p.add_argument("--status", choices=[s for s in GROUP_STATES if s != "closed"])
    p.add_argument("--goal-add", action="append")
    p.add_argument("--goal-done", type=int, action="append")
    p.add_argument("--goal-undone", type=int, action="append")
    p.add_argument("--note", help="current situation (one line)")
    p.add_argument("--waiting-user", help="what you are asking the user; empty string once resolved")
    p.add_argument("--report", help="path of the report")
    p = add("report-path", cmd_report_path, "decide where to save the report")
    p.add_argument("group")
    p.add_argument("title")
    p = add("send", cmd_send, "send a message to a member through herdr")
    p.add_argument("to", help="pm, pmo, <group>-leader or <group>-wk-<role>")
    p.add_argument("--body", help="message body; use - to read standard input (recommended)")
    p.add_argument("--body-file", help="read the message body from a file")
    p = add("dashboard", cmd_dashboard, "show progress and items that need attention")
    p.add_argument("--watch", action="store_true")
    p.add_argument("--interval", type=float, default=10)
    p.add_argument("--no-ui", action="store_true", help="with --watch: do not start the Report UI")
    p = add("ui", cmd_ui, "serve the Report UI (read-only pages of .project-team/) until Ctrl+C")
    p.add_argument("--port", type=int, help="only this port; default: fixed per project, next free if busy")
    help_text = "pm: register files or folders for the user to view in the Report UI"
    p = sub.add_parser("artifact", help=help_text, description=help_text)
    artifact_sub = p.add_subparsers(dest="action", required=True)
    p = artifact_sub.add_parser("add", help="register a file or folder (nothing is copied)")
    p.set_defaults(func=cmd_artifact_add)
    p.add_argument("path")
    p.add_argument("--title", required=True)
    p.add_argument("--group", default="", help="group name")
    p = artifact_sub.add_parser("list", help="show the registered artifacts")
    p.set_defaults(func=cmd_artifact_list)
    p = artifact_sub.add_parser("remove", help="unregister (the files are not touched)")
    p.set_defaults(func=cmd_artifact_remove)
    p.add_argument("number", type=int)
    help_text = "pmo: manage issues outside the missions"
    p = sub.add_parser("issue", help=help_text, description=help_text)
    issue_sub = p.add_subparsers(dest="action", required=True)

    def issue(name, func, help_text):
        p = issue_sub.add_parser(name, help=help_text, description=help_text)
        p.set_defaults(func=func)
        return p

    p = issue("add", cmd_issue_add, "record an issue")
    p.add_argument("--title", required=True)
    p.add_argument("--detail", default="")
    p.add_argument("--from", dest="source", default="", help="group name, pm, or user")
    p = issue("list", cmd_issue_list, "show unresolved issues")
    p.add_argument("--all", action="store_true", help="also show closed issues")
    p.add_argument("--json", action="store_true")
    p = issue("close", cmd_issue_close, "mark as resolved or dropped")
    p.add_argument("number", type=int)
    p.add_argument("--reason", choices=CLOSE_REASONS, required=True)
    p.add_argument("--note", default="")
    p = issue("github", cmd_issue_github, "register as a GitHub issue (preview only without --yes)")
    p.add_argument("number", type=int)
    p.add_argument("--repo", help="owner/name; default: the repository of root")
    p.add_argument("--yes", action="store_true", help="post it; needs the user's approval")
    issue("sync", cmd_issue_sync, "remove closed GitHub issues from the list")

    args = parser.parse_args()
    try:
        args.func(args)
    except Fail as e:
        print(f"pt: {e}", file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
