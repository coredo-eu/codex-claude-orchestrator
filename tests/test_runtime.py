#!/usr/bin/env python3
"""PTY lifecycle tests using a fake Claude executable and an isolated HOME."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "plugins/codex-claude-orchestrator/skills/claude-pty-agents/scripts"
LAUNCHER = SCRIPTS / "launch-worker.zsh"
ASSIGN = SCRIPTS / "assign-worker.zsh"
ROTATE = SCRIPTS / "rotate-worker.zsh"
COMPACTION_COUNTER = SCRIPTS / "worker-compaction-counter.zsh"
RETIRE = SCRIPTS / "retire-native-fallback.zsh"
RECONCILE_ORPHAN = SCRIPTS / "reconcile-orphan.zsh"
TOGGLE = SCRIPTS / "toggle-agents.zsh"
SETUP = SCRIPTS / "setup-native-agents.zsh"
NATIVE_RUNNER = SCRIPTS / "run-native-agent.zsh"
ROUTER = SCRIPTS / "worker-agent-router.zsh"


def require(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(message)


def start_pty(command: list[str], *, cwd: Path, env: dict[str, str]) -> tuple[subprocess.Popen[bytes], int]:
    master, slave = pty.openpty()
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    return process, master


def read_pty(process: subprocess.Popen[bytes], master: int, *, needle: str | None = None, timeout: float = 10.0) -> str:
    deadline = time.monotonic() + timeout
    chunks: list[bytes] = []
    while time.monotonic() < deadline:
        ready, _, _ = select.select([master], [], [], 0.1)
        if ready:
            try:
                chunk = os.read(master, 65536)
            except OSError as exc:
                if exc.errno == errno.EIO:
                    break
                raise
            if not chunk:
                break
            chunks.append(chunk)
            text = b"".join(chunks).decode("utf-8", errors="replace")
            if needle and needle in text:
                marker_offset = text.index(needle)
                if "\n" in text[marker_offset:] or "\r" in text[marker_offset:]:
                    return text
        if process.poll() is not None and not ready:
            break
    return b"".join(chunks).decode("utf-8", errors="replace")


def wait_for(path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {path}")


def process_is_live(pid: int) -> bool:
    observed = subprocess.run(
        ["ps", "-p", str(pid), "-o", "stat="], text=True, capture_output=True, check=False
    )
    state = observed.stdout.strip()
    return observed.returncode == 0 and bool(state) and not state.startswith("Z")


def wait_for_process_exit(pid: int, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not process_is_live(pid):
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for process {pid} to exit")


def option_value(argv: list[str], option: str) -> str:
    index = argv.index(option)
    return argv[index + 1]


def run_assign(
    zsh: str,
    repo: Path,
    worker_uuid: str,
    task_id: str,
    env: dict[str, str],
    *,
    continue_context: bool = False,
) -> subprocess.CompletedProcess[str]:
    command = [zsh, str(ASSIGN), str(repo), worker_uuid, task_id]
    if continue_context:
        command.append("--continue-current-context")
    return subprocess.run(command, cwd=repo, env=env, text=True, capture_output=True, check=False)


def marker_payload(completed: subprocess.CompletedProcess[str], marker: str) -> dict:
    line = next((line for line in completed.stdout.splitlines() if line.startswith(marker + " ")), "")
    require(bool(line), f"{marker} missing: {completed.stdout} {completed.stderr}")
    return json.loads(line.split(" ", 1)[1])


def run_rotate(
    zsh: str, repo: Path, worker_uuid: str, task_id: str, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            zsh,
            str(ROTATE),
            str(repo),
            worker_uuid,
            task_id,
            "--handoff",
            "ready_for_verification",
            "--custody-returned",
        ],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def write_fake_claude(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

record = Path(os.environ["FAKE_CLAUDE_RECORD"])
payload = {
    "argv": sys.argv[1:],
    "cwd": os.getcwd(),
    "subagent_model": os.environ.get("CLAUDE_CODE_SUBAGENT_MODEL"),
    "effort_level": os.environ.get("CLAUDE_CODE_EFFORT_LEVEL"),
    "disable_auto_memory": os.environ.get("CLAUDE_CODE_DISABLE_AUTO_MEMORY"),
    "disable_explore_plan": os.environ.get("CLAUDE_CODE_DISABLE_EXPLORE_PLAN_AGENTS"),
    "disable_git_instructions": os.environ.get("CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS"),
}
tmp = record.with_suffix(".tmp")
tmp.write_text(json.dumps(payload), encoding="utf-8")
tmp.replace(record)

child_record = os.environ.get("FAKE_CLAUDE_CHILD_PID")
if child_record:
    child = subprocess.Popen([
        sys.executable,
        "-c",
        "import time\\nwhile True: time.sleep(0.1)",
    ])
    Path(child_record).write_text(str(child.pid), encoding="utf-8")

def stop(_signum, _frame):
    raise SystemExit(0)

signal.signal(signal.SIGTERM, stop)
signal.signal(signal.SIGINT, stop)
while True:
    time.sleep(0.1)
""",
        encoding="utf-8",
    )
    path.chmod(0o755)


def write_fake_codex(path: Path) -> None:
    path.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

record = Path(os.environ["FAKE_CODEX_RECORD"])
payload = {
    "argv": sys.argv[1:],
    "stdin": sys.stdin.read(),
}
tmp = record.with_suffix(".tmp")
tmp.write_text(json.dumps(payload), encoding="utf-8")
tmp.replace(record)
print("isolated native result")
""",
        encoding="utf-8",
    )
    path.chmod(0o755)


def main() -> int:
    zsh = shutil.which("zsh")
    jq = shutil.which("jq")
    git = shutil.which("git")
    require(bool(zsh and jq and git), "zsh, jq, and git are required for runtime tests")

    route_models = {
        "explorer": "claude-haiku-5-5",
        "log-analyzer": "claude-haiku-5-5",
        "test-triager": "claude-haiku-5-5",
        "scout": "claude-haiku-5-5",
        "implementer": "claude-sonnet-5-5",
        "debugger": "claude-sonnet-5-5",
        "reviewer": "claude-opus-5-5",
        "security-reviewer": "claude-opus-5-5",
        "long-horizon": "claude-fable-5-1",
    }
    for role, model in route_models.items():
        for supplied_model in (None, model):
            tool_input = {"subagent_type": role, "prompt": "bounded outcome", "description": "test"}
            if supplied_model is not None:
                tool_input["model"] = supplied_model
            routed = subprocess.run(
                [zsh, str(ROUTER)],
                input=json.dumps(
                    {"hook_event_name": "PreToolUse", "tool_name": "Agent", "tool_input": tool_input}
                ),
                text=True,
                capture_output=True,
                check=False,
            )
            require(routed.returncode == 0 and not routed.stdout, f"valid route was denied: {role}")

    denied_route_inputs = (
        json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "explorer", "model": "opus"},
            }
        ),
        json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "long-horizon", "model": "claude-fable-5"},
            }
        ),
        json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "implementer", "model": "claude-sonnet-5"},
            }
        ),
        json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "scout", "model": "claude-haiku-4-5-20251001"},
            }
        ),
        json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "explorer", "model": "haiku"},
            }
        ),
        json.dumps(
            {
                "hook_event_name": "PreToolUse",
                "tool_name": "Agent",
                "tool_input": {"subagent_type": "general-purpose"},
            }
        ),
        "not-json",
    )
    for payload in denied_route_inputs:
        routed = subprocess.run(
            [zsh, str(ROUTER)], input=payload, text=True, capture_output=True, check=False
        )
        require(routed.returncode == 0, "router failed open through a nonzero hook error")
        decision = json.loads(routed.stdout)["hookSpecificOutput"]
        require(decision["permissionDecision"] == "deny", "invalid route was not denied")

    with tempfile.TemporaryDirectory(prefix="cco-test-") as temp:
        base = Path(temp).resolve()
        home = base / "home with space"
        repo = base / "repo with space"
        fake_bin = base / "fake bin"
        home.mkdir()
        repo.mkdir()
        fake_bin.mkdir()
        subprocess.run([git, "init", "-q", "-b", "main", str(repo)], check=True)

        fake_claude = fake_bin / "claude"
        write_fake_claude(fake_claude)
        record = base / "claude record.json"
        child_record = base / "claude child.pid"
        env = os.environ.copy()
        env.update(
            {
                "HOME": str(home),
                "CODEX_HOME": str(home / ".codex"),
                "PATH": f"{fake_bin}{os.pathsep}{env['PATH']}",
                "CODEX_THREAD_ID": "integration-thread",
                "CLAUDE_CODE_SUBAGENT_MODEL": "inherited-global-sentinel",
                "CLAUDE_CODE_EFFORT_LEVEL": "low",
                "CODEX_CLAUDE_SUBAGENT_MODEL": "legacy-global-sentinel",
                "FAKE_CLAUDE_RECORD": str(record),
                "FAKE_CLAUDE_CHILD_PID": str(child_record),
            }
        )

        # Keep this long-lived fixture explicitly unreserved so the test can
        # exercise legacy admission and same-root lifecycle isolation. Normal
        # launches below use the reserved-by-default path.
        worker, master = start_pty([zsh, str(LAUNCHER), str(repo), "--idle"], cwd=repo, env=env)
        output = read_pty(worker, master, needle="CODEX_PTY_WORKER_READY")
        require("CODEX_PTY_WORKER_READY" in output, f"worker did not become ready: {output}")
        ready_line = next((line for line in output.splitlines() if "CODEX_PTY_WORKER_READY " in line), "")
        require(bool(ready_line), "ready marker missing JSON")
        ready_payload = ready_line.split("CODEX_PTY_WORKER_READY ", 1)[1].strip()
        ready = json.loads(ready_payload)
        worker_uuid = ready["uuid"]
        lease = Path(ready["lease"])
        require(ready["root"] == str(repo), "ready marker did not preserve a root containing spaces")
        expected_agent_models = {
            "explorer": "claude-haiku-5-5",
            "log-analyzer": "claude-haiku-5-5",
            "test-triager": "claude-haiku-5-5",
            "scout": "claude-haiku-5-5",
            "implementer": "claude-sonnet-5-5",
            "debugger": "claude-sonnet-5-5",
            "reviewer": "claude-opus-5-5",
            "security-reviewer": "claude-opus-5-5",
            "long-horizon": "claude-fable-5-1",
        }
        expected_agent_efforts = {
            "explorer": None,
            "log-analyzer": None,
            "test-triager": None,
            "scout": None,
            "implementer": "high",
            "debugger": "xhigh",
            "reviewer": "medium",
            "security-reviewer": "xhigh",
            "long-horizon": "xhigh",
        }
        require(
            ready["runtime_schema"] == "5"
            and ready["context_state"] == "observed"
            and ready["context_compactions"] == 0
            and ready["stage_health_state"] == "observed"
            and ready["stage_health_policy"]["max_requests"] == 64
            and ready["lineage_kind"] == "standalone",
            f"new worker lifecycle marker drift: {ready}",
        )
        require(ready["admission_state"] == "idle_unreserved", "explicit idle launch acquired write admission")
        require(ready["agent_models"] == expected_agent_models, "ready marker model roster drift")
        wait_for(record)
        wait_for(child_record)
        child_pid = int(child_record.read_text(encoding="utf-8"))

        observed = json.loads(record.read_text(encoding="utf-8"))
        argv = observed["argv"]
        require(observed["cwd"] == str(repo), "fake Claude cwd drift")
        require(observed["subagent_model"] is None, "inherited global Claude model override was not cleared")
        require(observed["effort_level"] is None, "inherited global Claude effort override was not cleared")
        require(observed["disable_auto_memory"] == "1", "auto-memory was not disabled")
        require(observed["disable_explore_plan"] == "1", "built-in Explore/Plan agents were not disabled")
        require(observed["disable_git_instructions"] == "1", "automatic Git instructions were not disabled")
        require(option_value(argv, "--model") == "claude-sonnet-5-5", "parent model is not Claude Sonnet 5.5")
        require(option_value(argv, "--effort") == "high", "parent effort is not high")
        agents = json.loads(option_value(argv, "--agents"))
        require(
            {name: definition["model"] for name, definition in agents.items()} == expected_agent_models,
            "Claude CLI role model map drift",
        )
        require(
            {name: definition.get("effort") for name, definition in agents.items()} == expected_agent_efforts,
            "Claude CLI role effort map drift",
        )
        read_only_roles = (
            "explorer", "log-analyzer", "test-triager", "scout", "debugger", "reviewer", "security-reviewer"
        )
        require(
            all(agents[role]["tools"] == ["Read", "Grep", "Glob", "Bash"] for role in read_only_roles),
            "read-only Claude tool boundary drift",
        )
        require(
            all(agents[role].get("permissionMode") == "plan" for role in read_only_roles),
            "read-only Claude permission mode drift",
        )
        require(
            "Agent" not in {tool for definition in agents.values() for tool in definition["tools"]},
            "recursive Agent tool enabled",
        )
        require(option_value(argv, "--setting-sources") == "", "private settings sources were loaded")
        require("--strict-mcp-config" in argv, "strict MCP mode missing")
        require("--dangerously-skip-permissions" not in argv, "permission bypass was enabled")
        denied_agents = set(argv[argv.index("--disallowedTools") + 1 :])
        require(
            {
                "Agent(Explore)",
                "Agent(Plan)",
                "Agent(general-purpose)",
                "Agent(statusline-setup)",
                "Agent(claude-code-guide)",
            }.issubset(denied_agents),
            "built-in Claude agents were not denied",
        )

        settings_path = Path(option_value(argv, "--settings"))
        prompt_path = Path(option_value(argv, "--append-system-prompt-file"))
        runtime_dir = settings_path.parent
        require(str(runtime_dir).startswith(str(home / ".codex/claude-pty-sessions")), "runtime escaped private state")
        require(prompt_path.parent == runtime_dir, "worker does not use one runtime snapshot")
        require(stat.S_IMODE(runtime_dir.stat().st_mode) == 0o700, "runtime directory is not 0700")
        agents_path = runtime_dir / "worker-agents.json"
        for path in (settings_path, prompt_path, agents_path):
            require(stat.S_IMODE(path.stat().st_mode) == 0o600, f"snapshot is not 0600: {path.name}")
        require(json.loads(agents_path.read_text(encoding="utf-8")) == agents, "Claude did not receive roster snapshot")
        registration_dir = runtime_dir.parent
        require(
            (registration_dir / "runtime_schema_version").read_text(encoding="utf-8").strip() == "5",
            "schema file drift",
        )
        require(
            (registration_dir / "runtime_version").read_text(encoding="utf-8").strip() == "0.4.0",
            "runtime version drift",
        )
        hook_path = runtime_dir / "worker-subagent-contract.zsh"
        router_path = runtime_dir / "worker-agent-router.zsh"
        compaction_path = runtime_dir / "worker-compaction-counter.zsh"
        stage_guard_path = runtime_dir / "worker-stage-guard.zsh"
        require(stat.S_IMODE(hook_path.stat().st_mode) == 0o700, "hook snapshot is not 0700")
        require(stat.S_IMODE(router_path.stat().st_mode) == 0o700, "router snapshot is not 0700")
        require(stat.S_IMODE(compaction_path.stat().st_mode) == 0o700, "compaction snapshot is not 0700")
        require(stat.S_IMODE(stage_guard_path.stat().st_mode) == 0o700, "stage guard snapshot is not 0700")
        settings = json.loads(settings_path.read_text(encoding="utf-8"))
        require(settings["permissions"].get("defaultMode") == "auto", "Claude parent auto mode drift")
        hook_command = settings["hooks"]["SubagentStart"][0]["hooks"][0]["command"]
        require(
            shlex.split(hook_command) == [zsh, str(hook_path)],
            "settings hook is not pinned to the snapshot",
        )
        stage_config = settings["hooks"]["PreToolUse"][0]
        require(stage_config["matcher"] == "*", "stage guard does not match every parent tool")
        require(
            shlex.split(stage_config["hooks"][0]["command"])
            == [zsh, str(stage_guard_path), str(registration_dir)],
            "settings stage guard is not pinned to this registration",
        )
        router_config = settings["hooks"]["PreToolUse"][1]
        require(router_config["matcher"] == "Agent", "router hook does not match Agent")
        router_command = router_config["hooks"][0]["command"]
        require(
            shlex.split(router_command) == [zsh, str(router_path)],
            "settings router is not pinned to the snapshot",
        )
        compact_command = settings["hooks"]["PostCompact"][0]["hooks"][0]["command"]
        context_dir = registration_dir / "context"
        require(
            shlex.split(compact_command) == [zsh, str(compaction_path), str(context_dir)],
            "PostCompact hook is not pinned to this registration",
        )
        require(stat.S_IMODE(context_dir.stat().st_mode) == 0o700, "context directory is not 0700")
        for path in context_dir.iterdir():
            require(stat.S_IMODE(path.stat().st_mode) == 0o600, f"context state is not 0600: {path.name}")
        health_dir = registration_dir / "health"
        require(stat.S_IMODE(health_dir.stat().st_mode) == 0o700, "health directory is not 0700")
        require(
            json.loads((health_dir / "agent_calls_by_role.json").read_text(encoding="utf-8"))
            == {
                "schema_version": 1,
                "calls": {
                    "explorer": 0,
                    "log-analyzer": 0,
                    "test-triager": 0,
                    "scout": 0,
                    "implementer": 0,
                    "debugger": 0,
                    "reviewer": 0,
                    "security-reviewer": 0,
                    "long-horizon": 0,
                },
            },
            "per-role Agent counters drift",
        )
        health_policy = json.loads((health_dir / "policy.json").read_text(encoding="utf-8"))
        require(
            health_policy
            == {
                "schema_version": 1,
                "warn_requests": 32,
                "max_requests": 64,
                "warn_parent_tool_calls": 128,
                "max_parent_tool_calls": 256,
                "warn_cache_read_input_tokens": 131072,
                "max_cache_read_input_tokens": 262144,
                "warn_elapsed_seconds": 600,
                "max_elapsed_seconds": 1200,
            },
            f"stage policy defaults drift: {health_policy}",
        )
        for path in health_dir.iterdir():
            require(stat.S_IMODE(path.stat().st_mode) == 0o600, f"health state is not 0600: {path.name}")
        deny_rules = settings["permissions"]["deny"]
        require(
            f"Edit(/{home}/.claude/**)" in deny_rules and f"Edit(/{repo}/.codex/**)" in deny_rules,
            "absolute config deny rules are not rooted with the documented double-slash syntax",
        )
        require(not (home / ".claude").exists(), "launcher created or modified standalone Claude config")

        # A second live worker for the same thread/root is refused at launch.
        same_thread_env = env.copy()
        same_thread_env["FAKE_CLAUDE_RECORD"] = str(base / "same-thread record.json")
        same_thread_env.pop("FAKE_CLAUDE_CHILD_PID")
        same_thread, same_thread_master = start_pty([zsh, str(LAUNCHER), str(repo)], cwd=repo, env=same_thread_env)
        same_thread_output = read_pty(same_thread, same_thread_master)
        same_thread.wait(timeout=5)
        os.close(same_thread_master)
        require(same_thread.returncode == 75 and "CLAUDE_LAUNCH_THREAD_ROOT_LIVE" in same_thread_output, "same-thread/root launch was admitted")

        # Explicit diagnostic/prewarm mode may still launch an idle worker from
        # another thread. Normal launches reserve root and capacity instead.
        sibling_env = env.copy()
        sibling_env["CODEX_THREAD_ID"] = "sibling-thread"
        sibling_env["FAKE_CLAUDE_RECORD"] = str(base / "sibling record.json")
        sibling_env.pop("FAKE_CLAUDE_CHILD_PID")
        sibling, sibling_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--idle"], cwd=repo, env=sibling_env
        )
        sibling_output = read_pty(sibling, sibling_master, needle="CODEX_PTY_WORKER_READY")
        require(
            "CODEX_PTY_WORKER_READY" in sibling_output,
            f"a second Codex worker in the same root was rejected: {sibling_output}",
        )
        sibling_ready = json.loads(
            next(line for line in sibling_output.splitlines() if "CODEX_PTY_WORKER_READY " in line)
            .split("CODEX_PTY_WORKER_READY ", 1)[1]
            .strip()
        )
        sibling_uuid = sibling_ready["uuid"]
        sibling_lease = Path(sibling_ready["lease"])
        require(sibling_uuid != worker_uuid, "same-root workers shared a session UUID")
        require(sibling_lease != lease, "same-root workers shared one lease")
        require(
            lease.name == worker_uuid and sibling_lease.name == sibling_uuid,
            "leases are not keyed by session identity",
        )
        require(lease.is_dir() and sibling_lease.is_dir(), "concurrent same-root leases are not both durable")
        require(
            process_is_live(worker.pid) and process_is_live(sibling.pid),
            "two same-root workers are not simultaneously live",
        )

        # Admission is HOME-scoped, not profile-scoped. Normal launches reserve
        # root and one of two slots before READY, then assignment atomically
        # upgrades the reservation to access:write.
        admission_roots = [base / f"admission root {index}" for index in range(1, 4)]
        for admission_root in admission_roots:
            admission_root.mkdir()
        admission_workers: list[tuple[subprocess.Popen[bytes], int, dict[str, object], dict[str, str]]] = []
        for index, admission_root in enumerate(admission_roots[:2]):
            admission_env = env.copy()
            admission_env.update({
                "CODEX_THREAD_ID": f"admission-thread-{index}",
                "CODEX_HOME": str(base / f"profile-{index}"),
                "FAKE_CLAUDE_RECORD": str(base / f"admission-{index}.json"),
            })
            admission_env.pop("FAKE_CLAUDE_CHILD_PID", None)
            admission_worker, admission_master = start_pty([zsh, str(LAUNCHER), str(admission_root)], cwd=admission_root, env=admission_env)
            admission_output = read_pty(admission_worker, admission_master, needle="CODEX_PTY_WORKER_READY")
            admission_ready = json.loads(next(line for line in admission_output.splitlines() if "CODEX_PTY_WORKER_READY " in line).split("CODEX_PTY_WORKER_READY ", 1)[1].strip())
            require(admission_ready["admission_state"] == "reserved", "normal launch did not reserve admission")
            admission_workers.append((admission_worker, admission_master, admission_ready, admission_env))

        reserved_status = subprocess.run(
            [zsh, str(TOGGLE), "status"], env=env, text=True, capture_output=True, check=False
        )
        require(
            reserved_status.returncode == 0
            and "busy=2/2" in reserved_status.stdout
            and "active=0" in reserved_status.stdout
            and "reserved=2" in reserved_status.stdout,
            f"reserved admission status drift: {reserved_status}",
        )

        # Unknown assignment versions represent a mixed or future runtime. They
        # must stop admission/status rather than be ignored as free capacity.
        unknown_uuid = str(uuid.uuid4())
        unknown_assignment = home / ".codex/claude-pty-assignments" / f"{unknown_uuid}.json"
        unknown_assignment.write_text(
            json.dumps(
                {
                    "version": 99,
                    "state": "active",
                    "access": "write",
                    "session_uuid": unknown_uuid,
                    "root": str(admission_roots[2]),
                    "task_id": "future-stage",
                    "thread_hash": "0" * 64,
                    "assigned_at": "fixture",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        unknown_assignment.chmod(0o600)
        try:
            mixed_version_status = subprocess.run(
                [zsh, str(TOGGLE), "status"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
        finally:
            unknown_assignment.unlink()
        require(
            mixed_version_status.returncode == 70
            and "CLAUDE_STATUS_ASSIGNMENT_STATE_AMBIGUOUS" in mixed_version_status.stderr,
            "unknown assignment version was treated as free capacity",
        )

        third_env = env.copy()
        third_env.update({
            "CODEX_THREAD_ID": "admission-thread-2",
            "CODEX_HOME": str(base / "profile-2"),
            "FAKE_CLAUDE_RECORD": str(base / "admission-2.json"),
        })
        third_env.pop("FAKE_CLAUDE_CHILD_PID", None)
        blocked_third, blocked_third_master = start_pty(
            [zsh, str(LAUNCHER), str(admission_roots[2])], cwd=admission_roots[2], env=third_env
        )
        blocked_third_output = read_pty(blocked_third, blocked_third_master, timeout=10)
        blocked_third.wait(timeout=5)
        os.close(blocked_third_master)
        require(
            blocked_third.returncode == 77 and "CLAUDE_LAUNCH_CAPACITY_BUSY" in blocked_third_output,
            f"third window was created before capacity admission: {blocked_third_output}",
        )

        first_admission = run_assign(zsh, admission_roots[0], str(admission_workers[0][2]["uuid"]), "stage-one", admission_workers[0][3])
        second_admission = run_assign(zsh, admission_roots[1], str(admission_workers[1][2]["uuid"]), "stage-two", admission_workers[1][3])
        duplicate_admission = run_assign(zsh, admission_roots[0], str(admission_workers[0][2]["uuid"]), "stage-one", admission_workers[0][3])
        require(first_admission.returncode == 0 and second_admission.returncode == 0, "two cross-profile busy assignments were not admitted")
        require(duplicate_admission.returncode == 79 and "CLAUDE_ASSIGN_DUPLICATE_ACTIVE" in duplicate_admission.stderr, "duplicate assignment could resend a prompt")
        busy_status = subprocess.run(
            [zsh, str(TOGGLE), "status"], env=env, text=True, capture_output=True, check=False
        )
        require(
            busy_status.returncode == 0
            and "busy=2/2" in busy_status.stdout
            and "active=2" in busy_status.stdout
            and "reserved=0" in busy_status.stdout
            and "orphaned=0" in busy_status.stdout
            and "blocked_roots=2" in busy_status.stdout,
            f"shared busy status drift: {busy_status}",
        )

        admission_workers[0][0].terminate()
        admission_workers[0][0].wait(timeout=5)
        os.close(admission_workers[0][1])

        third_worker, third_master = start_pty(
            [zsh, str(LAUNCHER), str(admission_roots[2])], cwd=admission_roots[2], env=third_env
        )
        third_output = read_pty(third_worker, third_master, needle="CODEX_PTY_WORKER_READY")
        third_ready = json.loads(
            next(line for line in third_output.splitlines() if "CODEX_PTY_WORKER_READY " in line)
            .split("CODEX_PTY_WORKER_READY ", 1)[1]
            .strip()
        )
        require(third_ready["admission_state"] == "reserved", "freed capacity did not admit a reservation")
        admission_workers.append((third_worker, third_master, third_ready, third_env))

        # Liveness is tri-state. Once the worker is dead, a malformed
        # registration is neither live nor proven dead, so admission and status
        # must fail closed instead of freeing capacity or reporting an orphan.
        first_registration = home / ".codex/claude-pty-sessions" / str(admission_workers[0][2]["uuid"])
        first_name = first_registration / "name"
        hidden_first_name = first_registration / ".hidden-name"
        first_name.rename(hidden_first_name)
        try:
            unproven_admission = run_assign(
                zsh,
                admission_roots[2],
                str(admission_workers[2][2]["uuid"]),
                "stage-three",
                admission_workers[2][3],
            )
            unproven_status = subprocess.run(
                [zsh, str(TOGGLE), "status"],
                env=env,
                text=True,
                capture_output=True,
                check=False,
            )
        finally:
            hidden_first_name.rename(first_name)
        require(
            unproven_admission.returncode == 70
            and "CLAUDE_ASSIGN_LIVENESS_UNPROVEN" in unproven_admission.stderr,
            f"unproven liveness freed assignment capacity: {unproven_admission}",
        )

        invalid_max_env = admission_workers[2][3].copy()
        invalid_max_env["CODEX_CLAUDE_MAX_BUSY_WORKERS"] = "3"
        invalid_max = run_assign(
            zsh,
            admission_roots[2],
            str(admission_workers[2][2]["uuid"]),
            "stage-three",
            invalid_max_env,
        )
        require(
            invalid_max.returncode == 64 and "INVALID_MAX_BUSY_WORKERS" in invalid_max.stderr,
            "a process raised the shared busy ceiling above two",
        )
        require(
            unproven_status.returncode == 70
            and "CLAUDE_STATUS_LIVENESS_UNPROVEN" in unproven_status.stderr,
            f"status classified unproven liveness as live or orphaned: {unproven_status}",
        )

        after_orphan = run_assign(
            zsh,
            admission_roots[2],
            str(admission_workers[2][2]["uuid"]),
            "stage-three",
            admission_workers[2][3],
        )
        require(after_orphan.returncode == 0, "dead active record still consumed busy capacity")
        orphan_status = subprocess.run(
            [zsh, str(TOGGLE), "status"], env=env, text=True, capture_output=True, check=False
        )
        require(
            orphan_status.returncode == 0
            and "busy=2/2" in orphan_status.stdout
            and "active=3" in orphan_status.stdout
            and "reserved=0" in orphan_status.stdout
            and "orphaned=1" in orphan_status.stdout
            and "blocked_roots=3" in orphan_status.stdout,
            f"orphan status drift: {orphan_status}",
        )

        # Foreign active write custody is never cleared automatically. An
        # operator can reconcile only a proven-dead exact tuple through a
        # preview/token/apply flow; the worktree and registration remain.
        operator_env = env.copy()
        operator_env["CODEX_THREAD_ID"] = "operator-reconciliation-thread"
        live_reconcile = subprocess.run(
            [
                zsh,
                str(RECONCILE_ORPHAN),
                str(admission_roots[1]),
                str(admission_workers[1][2]["uuid"]),
                "stage-two",
            ],
            cwd=admission_roots[1],
            env=operator_env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(
            live_reconcile.returncode == 75
            and "CLAUDE_ORPHAN_WORKER_STILL_LIVE" in live_reconcile.stderr,
            "operator reconciliation could abandon a live worker",
        )
        orphan_uuid = str(admission_workers[0][2]["uuid"])
        orphan_sentinel = admission_roots[0] / "preserve-me.txt"
        orphan_sentinel.write_text("preserved\n", encoding="utf-8")
        mismatched_reconcile = subprocess.run(
            [zsh, str(RECONCILE_ORPHAN), str(admission_roots[0]), orphan_uuid, "wrong-stage"],
            cwd=admission_roots[0],
            env=operator_env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(
            mismatched_reconcile.returncode == 77
            and "CLAUDE_ORPHAN_ASSIGNMENT_MISMATCH" in mismatched_reconcile.stderr,
            "operator reconciliation did not require the exact task tuple",
        )
        orphan_preview = subprocess.run(
            [zsh, str(RECONCILE_ORPHAN), str(admission_roots[0]), orphan_uuid, "stage-one"],
            cwd=admission_roots[0],
            env=operator_env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(orphan_preview.returncode == 0, f"orphan preview failed: {orphan_preview}")
        orphan_preview_payload = marker_payload(orphan_preview, "CODEX_PTY_ORPHAN_PREVIEW")
        orphan_token = orphan_preview_payload["confirmation_token"]
        require(
            orphan_preview_payload["worker_state"] == "proven_dead"
            and orphan_preview_payload["retirement_exists"] is False,
            f"orphan preview did not prove the bounded transition: {orphan_preview_payload}",
        )
        orphan_record = home / ".codex/claude-pty-assignments" / f"{orphan_uuid}.json"
        require(
            json.loads(orphan_record.read_text(encoding="utf-8"))["state"] == "active",
            "orphan preview mutated custody",
        )
        wrong_confirmation = subprocess.run(
            [
                zsh,
                str(RECONCILE_ORPHAN),
                str(admission_roots[0]),
                orphan_uuid,
                "stage-one",
                "--apply",
                "0" * 64,
            ],
            cwd=admission_roots[0],
            env=operator_env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(
            wrong_confirmation.returncode == 77
            and "CLAUDE_ORPHAN_CONFIRMATION_MISMATCH" in wrong_confirmation.stderr,
            "orphan reconciliation accepted a stale or fabricated token",
        )
        orphan_apply = subprocess.run(
            [
                zsh,
                str(RECONCILE_ORPHAN),
                str(admission_roots[0]),
                orphan_uuid,
                "stage-one",
                "--apply",
                orphan_token,
            ],
            cwd=admission_roots[0],
            env=operator_env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(orphan_apply.returncode == 0, f"orphan reconciliation failed: {orphan_apply}")
        orphan_result = marker_payload(orphan_apply, "CODEX_PTY_ORPHAN_RECONCILED")
        require(
            orphan_result["state"] == "abandoned_orphan"
            and orphan_sentinel.read_text(encoding="utf-8") == "preserved\n"
            and json.loads(orphan_record.read_text(encoding="utf-8"))["state"] == "abandoned_orphan",
            f"orphan reconciliation altered worktree state or failed to terminalize: {orphan_result}",
        )
        abandoned_resume, abandoned_resume_master = start_pty(
            [zsh, str(LAUNCHER), str(admission_roots[0]), "--resume", orphan_uuid],
            cwd=admission_roots[0],
            env=admission_workers[0][3],
        )
        abandoned_resume_output = read_pty(abandoned_resume, abandoned_resume_master, timeout=10)
        abandoned_resume.wait(timeout=5)
        os.close(abandoned_resume_master)
        require(
            abandoned_resume.returncode == 77 and "CLAUDE_RESUME_RETIRED" in abandoned_resume_output,
            "operator-reconciled orphan was resumable",
        )

        for admission_worker, admission_master, _, _ in admission_workers[1:]:
            admission_worker.terminate()
            admission_worker.wait(timeout=5)
            os.close(admission_master)

        # A foreign Codex thread may never steer a session it does not own.
        foreign_env = env.copy()
        foreign_env["CODEX_THREAD_ID"] = "foreign-thread"
        foreign_assign = run_assign(zsh, repo, sibling_uuid, "foreign-task", foreign_env)
        require(
            foreign_assign.returncode == 77 and "CLAUDE_ASSIGN_OWNERSHIP_UNPROVEN" in foreign_assign.stderr,
            f"a foreign Codex thread assigned an owned session: {foreign_assign}",
        )
        foreign_rotate = run_rotate(zsh, repo, sibling_uuid, "foreign-task", foreign_env)
        require(
            foreign_rotate.returncode == 77 and "CLAUDE_ROTATE_OWNERSHIP_UNPROVEN" in foreign_rotate.stderr,
            f"a foreign Codex thread rotated an owned session: {foreign_rotate}",
        )
        foreign_retire = subprocess.run(
            [zsh, str(RETIRE), str(repo), sibling_uuid, "foreign-task"],
            cwd=repo,
            env=foreign_env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(
            foreign_retire.returncode == 77 and "CLAUDE_RETIRE_OWNERSHIP_UNPROVEN" in foreign_retire.stderr,
            f"a foreign Codex thread retired an owned session: {foreign_retire}",
        )

        # Resuming a UUID that is already live remains refused, and the lease
        # directory is not the only proof: with the lease removed, the exact
        # registered process group must still refuse the second attachment.
        def resume_sibling(label: str) -> tuple[int, str]:
            attempt, attempt_master = start_pty(
                [zsh, str(LAUNCHER), str(repo), "--resume", sibling_uuid], cwd=repo, env=sibling_env
            )
            attempt_output = read_pty(attempt, attempt_master, timeout=10)
            attempt.wait(timeout=5)
            os.close(attempt_master)
            return attempt.returncode, attempt_output

        duplicate_code, duplicate_output = resume_sibling("lease present")
        require(
            duplicate_code == 75 and "CLAUDE_RESUME_WORKER_STILL_LIVE" in duplicate_output,
            f"a live session was resumed twice: rc={duplicate_code} {duplicate_output}",
        )

        hidden_sibling_lease = sibling_lease.parent / f".hidden-{sibling_lease.name}"
        sibling_lease.rename(hidden_sibling_lease)
        leaseless_code, leaseless_output = resume_sibling("lease removed")
        hidden_sibling_lease.rename(sibling_lease)
        require(
            leaseless_code == 75 and "CLAUDE_RESUME_WORKER_STILL_LIVE" in leaseless_output,
            f"a live session was resumed twice once its lease was gone: rc={leaseless_code} {leaseless_output}",
        )

        # One worker can complete its lifecycle while another same-root worker
        # stays live and untouched.
        sibling.terminate()
        sibling.wait(timeout=5)
        os.close(sibling_master)

        # Registration state that cannot prove death fails closed rather than
        # reading as a dead worker.
        sibling_registration = home / ".codex/claude-pty-sessions" / sibling_uuid
        sibling_name_file = sibling_registration / "name"
        hidden_name = sibling_registration / ".hidden-name"
        sibling_name_file.rename(hidden_name)
        unprovable_rotate = run_rotate(zsh, repo, sibling_uuid, "unprovable", sibling_env)
        hidden_name.rename(sibling_name_file)
        require(
            unprovable_rotate.returncode == 70
            and "CLAUDE_ROTATE_LIVENESS_UNPROVEN" in unprovable_rotate.stderr,
            f"incomplete registration state read as a dead worker: {unprovable_rotate}",
        )

        sibling_rotated = run_rotate(zsh, repo, sibling_uuid, "sibling-rotation", sibling_env)
        require(
            sibling_rotated.returncode == 0,
            f"rotation was blocked by an unrelated live same-root worker: {sibling_rotated}",
        )
        require(process_is_live(worker.pid), "rotating one worker disturbed another same-root worker")

        # A visible standalone Claude rooted in the same scope is neither
        # adopted nor treated as a conflict.
        # The symlink keeps the process name `claude` while its canonical cwd is
        # the same repository: exactly the shape the removed cwd scan rejected.
        standalone_bin_dir = base / "standalone-bin"
        standalone_bin_dir.mkdir()
        standalone_bin = standalone_bin_dir / "claude"
        # Linux runners may ship a multi-call coreutils (uutils) whose `sleep`
        # refuses to run under another name. There the stand-in is a script:
        # Linux names a script's process after the script file (`claude`).
        # macOS keeps the plain `sleep` symlink.
        if sys.platform == "darwin":
            os.symlink("/bin/sleep", standalone_bin)
        else:
            standalone_bin.write_text(
                '#!/bin/sh\ntrap \'kill "$child" 2>/dev/null; exit 0\' TERM INT\n'
                '/bin/sleep "$1" &\nchild=$!\nwait "$child"\n',
                encoding="utf-8",
            )
            standalone_bin.chmod(0o755)
        standalone = subprocess.Popen(
            [str(standalone_bin), "60"],
            cwd=repo,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            beside_env = env.copy()
            beside_env["CODEX_THREAD_ID"] = "beside-thread"
            beside_env["FAKE_CLAUDE_RECORD"] = str(base / "beside record.json")
            beside_env.pop("FAKE_CLAUDE_CHILD_PID")
            beside, beside_master = start_pty([zsh, str(LAUNCHER), str(repo)], cwd=repo, env=beside_env)
            beside_output = read_pty(beside, beside_master, needle="CODEX_PTY_WORKER_READY")
            require(
                "CODEX_PTY_WORKER_READY" in beside_output,
                f"a visible standalone Claude blocked a Codex launch: {beside_output}",
            )
            beside_ready = json.loads(
                next(line for line in beside_output.splitlines() if "CODEX_PTY_WORKER_READY " in line)
                .split("CODEX_PTY_WORKER_READY ", 1)[1]
                .strip()
            )
            require(beside_ready["admission_state"] == "reserved", "normal standalone-adjacent launch was unreserved")
            beside.terminate()
            beside.wait(timeout=5)
            os.close(beside_master)
            beside_assignment = (
                home / ".codex/claude-pty-assignments" / f"{beside_ready['uuid']}.json"
            )
            require(
                json.loads(beside_assignment.read_text(encoding="utf-8"))["state"] == "reserved",
                "dead unassigned worker lost its durable reservation before reconciliation",
            )
            require(process_is_live(standalone.pid), "the launcher disturbed a standalone Claude process")
        finally:
            if standalone.poll() is None:
                standalone.terminate()
                standalone.wait(timeout=5)

        # The gate is driven only by completed compactions. It stores one
        # content-free line per event and one acknowledged generation.
        first_assignment = run_assign(zsh, repo, worker_uuid, "runtime-test", env)
        require(first_assignment.returncode == 0, f"fresh assignment was refused: {first_assignment}")
        require(
            json.loads(beside_assignment.read_text(encoding="utf-8"))["state"] == "cancelled_unassigned"
            and (
                home
                / ".codex/claude-pty-sessions"
                / str(beside_ready["uuid"])
                / "retirement.json"
            ).is_file(),
            "dead access:none reservation was not safely tombstoned during admission",
        )
        stage_assignment = json.loads((health_dir / "assignment.json").read_text(encoding="utf-8"))
        require(
            stage_assignment["task_id"] == "runtime-test"
            and stage_assignment["assigned_at_epoch"] > 0,
            f"stage assignment baseline drift: {stage_assignment}",
        )

        summary_sentinel = "SUMMARY-SENTINEL-MUST-NOT-PERSIST"
        compact_payload = json.dumps(
            {
                "hook_event_name": "PostCompact",
                "session_id": worker_uuid,
                "trigger": "auto",
                "compact_summary": summary_sentinel,
            }
        )
        for _ in range(2):
            observed_compact = subprocess.run(
                [zsh, str(compaction_path), str(context_dir)],
                input=compact_payload,
                text=True,
                capture_output=True,
                check=False,
            )
            require(
                observed_compact.returncode == 0
                and summary_sentinel not in observed_compact.stdout
                and summary_sentinel not in observed_compact.stderr,
                "PostCompact observer exposed its payload",
            )
        require(
            (context_dir / "compactions.log").read_text(encoding="utf-8") == "1\n1\n",
            "completed compactions were not counted append-only",
        )
        persisted = subprocess.run(
            ["grep", "-rl", summary_sentinel, str(home)], text=True, capture_output=True, check=False
        )
        require(not persisted.stdout.strip(), f"compact summary was persisted: {persisted.stdout}")

        gated = run_assign(zsh, repo, worker_uuid, "post-compact-task", env)
        require(
            gated.returncode == 77 and "CLAUDE_ASSIGN_SESSION_BUSY" in gated.stderr,
            f"active stage accepted a second task: {gated}",
        )
        same_generation = run_assign(zsh, repo, worker_uuid, "related-task", env)
        require(
            same_generation.returncode == 77 and "CLAUDE_ASSIGN_SESSION_BUSY" in same_generation.stderr,
            f"active stage accepted another task: {same_generation}",
        )

        subprocess.run(
            [zsh, str(compaction_path), str(context_dir)],
            input=compact_payload,
            text=True,
            capture_output=True,
            check=True,
        )
        next_generation = run_assign(zsh, repo, worker_uuid, "next-generation", env)
        require(next_generation.returncode == 77 and "CLAUDE_ASSIGN_SESSION_BUSY" in next_generation.stderr, "active stage accepted another task")

        acknowledged_path = context_dir / "acknowledged_compactions"
        acknowledged_value = acknowledged_path.read_text(encoding="utf-8")
        acknowledged_path.write_text("corrupt\n", encoding="utf-8")
        corrupt_state = run_assign(zsh, repo, worker_uuid, "corrupt-state", env)
        require(
            corrupt_state.returncode == 77 and "CLAUDE_ASSIGN_SESSION_BUSY" in corrupt_state.stderr,
            "active stage accepted another task after corrupt context",
        )
        acknowledged_path.write_text(acknowledged_value, encoding="utf-8")

        events_path = context_dir / "compactions.log"
        events_path.chmod(0o400)
        failed_observer = subprocess.run(
            [zsh, str(compaction_path), str(context_dir)],
            input=compact_payload,
            text=True,
            capture_output=True,
            check=False,
        )
        events_path.chmod(0o600)
        pending = list(context_dir.glob(".compaction-pending.*"))
        require(failed_observer.returncode == 0 and len(pending) == 1, "observer append failure was not durable")
        lost_event = run_assign(zsh, repo, worker_uuid, "lost-event", env)
        require(
            lost_event.returncode == 77 and "CLAUDE_ASSIGN_SESSION_BUSY" in lost_event.stderr,
            "active stage accepted another task after a lost compaction",
        )
        pending[0].rmdir()

        # Hide the lease to prove retirement also scans the exact registered
        # process and fails closed when lease state is missing.
        hidden_lease = lease.parent / f".hidden-{lease.name}"
        lease.rename(hidden_lease)
        live_retire = subprocess.run(
            [zsh, str(RETIRE), str(repo), worker_uuid, "runtime-test"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(live_retire.returncode == 75, f"live retirement did not fail closed: {live_retire}")
        require("CLAUDE_RETIRE_WORKER_STILL_LIVE" in live_retire.stderr, "live retirement reason missing")
        hidden_lease.rename(lease)

        worker.terminate()
        worker.wait(timeout=5)
        os.close(master)
        require(process_is_live(child_pid), "fake descendant did not survive the parent for custody testing")

        descendant_retire = subprocess.run(
            [zsh, str(RETIRE), str(repo), worker_uuid, "runtime-test"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(descendant_retire.returncode == 75, "retirement ignored a surviving process-group descendant")
        require("CLAUDE_RETIRE_WORKER_STILL_LIVE" in descendant_retire.stderr, "descendant reason missing")
        os.killpg(worker.pid, signal.SIGTERM)
        wait_for_process_exit(child_pid)

        # A schema-4 registration predating per-role telemetry keeps its exact
        # eight-role roster and resumes without agent_calls_by_role.json.
        parent_model_path = registration_dir / "parent_model"
        exact_parent_model = parent_model_path.read_text(encoding="utf-8")
        exact_agents_snapshot = agents_path.read_text(encoding="utf-8")
        opus_root = base / "opus route root"; opus_root.mkdir()
        opus_env = env.copy()
        opus_env.update({"CODEX_THREAD_ID": "opus-route-thread", "FAKE_CLAUDE_RECORD": str(base / "opus-route.json"), "CODEX_CLAUDE_PARENT_MODEL": "claude-opus-5-5", "CODEX_CLAUDE_PARENT_ROUTE_CLASS": "judgment", "CODEX_CLAUDE_PARENT_ROUTE_REASON": "independent_review"})
        opus_env.pop("FAKE_CLAUDE_CHILD_PID", None)
        opus_worker, opus_master = start_pty([zsh, str(LAUNCHER), str(opus_root)], cwd=opus_root, env=opus_env)
        opus_output = read_pty(opus_worker, opus_master, needle="CODEX_PTY_WORKER_READY")
        opus_ready = json.loads(next(line for line in opus_output.splitlines() if "CODEX_PTY_WORKER_READY " in line).split("CODEX_PTY_WORKER_READY ", 1)[1].strip())
        require(opus_ready["parent_route"] == {"class": "judgment", "reason": "independent_review"}, "documented Opus READY route metadata missing")
        opus_worker.terminate(); opus_worker.wait(timeout=5); os.close(opus_master)
        rejected_opus_env = env.copy()
        rejected_opus_env.update({"CODEX_THREAD_ID": "opus-reject-thread", "FAKE_CLAUDE_RECORD": str(base / "opus-reject.json"), "CODEX_CLAUDE_PARENT_MODEL": "claude-opus-5-5"})
        rejected_opus, rejected_opus_master = start_pty([zsh, str(LAUNCHER), str(opus_root)], cwd=opus_root, env=rejected_opus_env)
        rejected_opus_output = read_pty(rejected_opus, rejected_opus_master, timeout=10)
        rejected_opus.wait(timeout=5); os.close(rejected_opus_master)
        require(rejected_opus.returncode == 64 and "OPUS_PARENT_ROUTE_REQUIRED" in rejected_opus_output, "unrouted Opus parent was accepted")
        old_opus_env = env.copy()
        old_opus_env.update({"CODEX_THREAD_ID": "opus-old-thread", "FAKE_CLAUDE_RECORD": str(base / "opus-old.json"), "CODEX_CLAUDE_PARENT_MODEL": "claude-opus-5", "CODEX_CLAUDE_PARENT_ROUTE_CLASS": "judgment", "CODEX_CLAUDE_PARENT_ROUTE_REASON": "independent_review"})
        old_opus, old_opus_master = start_pty([zsh, str(LAUNCHER), str(opus_root)], cwd=opus_root, env=old_opus_env)
        old_opus_output = read_pty(old_opus, old_opus_master, timeout=10)
        old_opus.wait(timeout=5); os.close(old_opus_master)
        require(old_opus.returncode == 64 and "INVALID_PARENT_MODEL" in old_opus_output, "new session accepted retired Opus 5 parent")

        # A new session also rejects the retired Sonnet 5 parent override;
        # only an exact prior snapshot may keep it, on resume.
        sonnet_root = base / "sonnet route root"; sonnet_root.mkdir()
        old_sonnet_env = env.copy()
        old_sonnet_env.update({"CODEX_THREAD_ID": "sonnet-old-thread", "FAKE_CLAUDE_RECORD": str(base / "sonnet-old.json"), "CODEX_CLAUDE_PARENT_MODEL": "claude-sonnet-5"})
        old_sonnet_env.pop("FAKE_CLAUDE_CHILD_PID", None)
        old_sonnet, old_sonnet_master = start_pty([zsh, str(LAUNCHER), str(sonnet_root)], cwd=sonnet_root, env=old_sonnet_env)
        old_sonnet_output = read_pty(old_sonnet, old_sonnet_master, timeout=10)
        old_sonnet.wait(timeout=5); os.close(old_sonnet_master)
        require(old_sonnet.returncode == 64 and "INVALID_PARENT_MODEL" in old_sonnet_output, "new session accepted retired Sonnet 5 parent")

        legacy_opus_agents = {name: dict(definition) for name, definition in agents.items()}
        legacy_opus_agents["reviewer"]["model"] = "claude-opus-5"
        legacy_opus_agents["security-reviewer"]["model"] = "claude-opus-5"
        agents_path.write_text(json.dumps(legacy_opus_agents, indent=2) + "\n", encoding="utf-8")
        parent_model_path.write_text("claude-opus-5\n", encoding="utf-8")
        legacy_opus_record = base / "legacy opus 5 snapshot resume record.json"
        legacy_opus_env = env.copy()
        legacy_opus_env["FAKE_CLAUDE_RECORD"] = str(legacy_opus_record)
        legacy_opus_env.pop("FAKE_CLAUDE_CHILD_PID")
        legacy_opus_worker, legacy_opus_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=legacy_opus_env
        )
        legacy_opus_output = read_pty(legacy_opus_worker, legacy_opus_master, needle="CODEX_PTY_WORKER_READY")
        require("CODEX_PTY_WORKER_READY" in legacy_opus_output, f"Opus 5 snapshot did not resume: {legacy_opus_output}")
        wait_for(legacy_opus_record)
        legacy_opus_observed = json.loads(legacy_opus_record.read_text(encoding="utf-8"))
        require(option_value(legacy_opus_observed["argv"], "--model") == "claude-opus-5", "Opus 5 parent snapshot drift")
        require(
            json.loads(option_value(legacy_opus_observed["argv"], "--agents")) == legacy_opus_agents,
            "Opus 5 role snapshot drift",
        )
        legacy_opus_worker.terminate()
        legacy_opus_worker.wait(timeout=5)
        os.close(legacy_opus_master)

        legacy_opus_agents["security-reviewer"]["model"] = "claude-opus-5-5"
        agents_path.write_text(json.dumps(legacy_opus_agents, indent=2) + "\n", encoding="utf-8")
        mixed_opus, mixed_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=legacy_opus_env
        )
        mixed_output = read_pty(mixed_opus, mixed_master, timeout=10)
        mixed_opus.wait(timeout=5)
        os.close(mixed_master)
        require(mixed_opus.returncode == 66 and "WORKER_AGENTS_INVALID" in mixed_output,
                "resume accepted an inconsistent Opus role pair")

        # A session registered before the Fable 5.1 route keeps its pinned
        # long-horizon snapshot on resume; only new workers get the new roster.
        legacy_fable_agents = {name: dict(definition) for name, definition in agents.items()}
        legacy_fable_agents["long-horizon"]["model"] = "claude-fable-5"
        agents_path.write_text(json.dumps(legacy_fable_agents, indent=2) + "\n", encoding="utf-8")
        parent_model_path.write_text(exact_parent_model, encoding="utf-8")
        legacy_fable_record = base / "legacy fable 5 snapshot resume record.json"
        legacy_fable_env = env.copy()
        legacy_fable_env["FAKE_CLAUDE_RECORD"] = str(legacy_fable_record)
        legacy_fable_env.pop("FAKE_CLAUDE_CHILD_PID")
        legacy_fable_worker, legacy_fable_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=legacy_fable_env
        )
        legacy_fable_output = read_pty(legacy_fable_worker, legacy_fable_master, needle="CODEX_PTY_WORKER_READY")
        require("CODEX_PTY_WORKER_READY" in legacy_fable_output, f"Fable 5 snapshot did not resume: {legacy_fable_output}")
        wait_for(legacy_fable_record)
        legacy_fable_observed = json.loads(legacy_fable_record.read_text(encoding="utf-8"))
        require(
            json.loads(option_value(legacy_fable_observed["argv"], "--agents")) == legacy_fable_agents,
            "Fable 5 role snapshot drift",
        )
        legacy_fable_worker.terminate()
        legacy_fable_worker.wait(timeout=5)
        os.close(legacy_fable_master)

        # A session registered before the Sonnet/Haiku 5.5 route keeps its
        # pinned implementer/debugger snapshot on resume; only new workers
        # get the new roster.
        legacy_sonnet_agents = {name: dict(definition) for name, definition in agents.items()}
        legacy_sonnet_agents["implementer"]["model"] = "claude-sonnet-5"
        legacy_sonnet_agents["debugger"]["model"] = "claude-sonnet-5"
        agents_path.write_text(json.dumps(legacy_sonnet_agents, indent=2) + "\n", encoding="utf-8")
        parent_model_path.write_text(exact_parent_model, encoding="utf-8")
        legacy_sonnet_record = base / "legacy sonnet 5 snapshot resume record.json"
        legacy_sonnet_env = env.copy()
        legacy_sonnet_env["FAKE_CLAUDE_RECORD"] = str(legacy_sonnet_record)
        legacy_sonnet_env.pop("FAKE_CLAUDE_CHILD_PID")
        legacy_sonnet_worker, legacy_sonnet_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=legacy_sonnet_env
        )
        legacy_sonnet_output = read_pty(legacy_sonnet_worker, legacy_sonnet_master, needle="CODEX_PTY_WORKER_READY")
        require("CODEX_PTY_WORKER_READY" in legacy_sonnet_output, f"Sonnet 5 snapshot did not resume: {legacy_sonnet_output}")
        wait_for(legacy_sonnet_record)
        legacy_sonnet_observed = json.loads(legacy_sonnet_record.read_text(encoding="utf-8"))
        require(
            json.loads(option_value(legacy_sonnet_observed["argv"], "--agents")) == legacy_sonnet_agents,
            "Sonnet 5 role snapshot drift",
        )
        legacy_sonnet_worker.terminate()
        legacy_sonnet_worker.wait(timeout=5)
        os.close(legacy_sonnet_master)

        legacy_sonnet_agents["debugger"]["model"] = "claude-sonnet-5-5"
        agents_path.write_text(json.dumps(legacy_sonnet_agents, indent=2) + "\n", encoding="utf-8")
        mixed_sonnet, mixed_sonnet_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=legacy_sonnet_env
        )
        mixed_sonnet_output = read_pty(mixed_sonnet, mixed_sonnet_master, timeout=10)
        mixed_sonnet.wait(timeout=5)
        os.close(mixed_sonnet_master)
        require(mixed_sonnet.returncode == 66 and "WORKER_AGENTS_INVALID" in mixed_sonnet_output,
                "resume accepted an inconsistent Sonnet role pair")

        # Same rule for the explorer/log-analyzer/test-triager/scout roster:
        # a pinned Haiku 4.5 snapshot resumes unchanged, but a mixed roster
        # (some roles upgraded, some not) is rejected.
        legacy_haiku_agents = {name: dict(definition) for name, definition in agents.items()}
        for role in ("explorer", "log-analyzer", "test-triager", "scout"):
            legacy_haiku_agents[role]["model"] = "claude-haiku-4-5-20251001"
        agents_path.write_text(json.dumps(legacy_haiku_agents, indent=2) + "\n", encoding="utf-8")
        parent_model_path.write_text(exact_parent_model, encoding="utf-8")
        legacy_haiku_record = base / "legacy haiku 4.5 snapshot resume record.json"
        legacy_haiku_env = env.copy()
        legacy_haiku_env["FAKE_CLAUDE_RECORD"] = str(legacy_haiku_record)
        legacy_haiku_env.pop("FAKE_CLAUDE_CHILD_PID")
        legacy_haiku_worker, legacy_haiku_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=legacy_haiku_env
        )
        legacy_haiku_output = read_pty(legacy_haiku_worker, legacy_haiku_master, needle="CODEX_PTY_WORKER_READY")
        require("CODEX_PTY_WORKER_READY" in legacy_haiku_output, f"Haiku 4.5 snapshot did not resume: {legacy_haiku_output}")
        wait_for(legacy_haiku_record)
        legacy_haiku_observed = json.loads(legacy_haiku_record.read_text(encoding="utf-8"))
        require(
            json.loads(option_value(legacy_haiku_observed["argv"], "--agents")) == legacy_haiku_agents,
            "Haiku 4.5 role snapshot drift",
        )
        legacy_haiku_worker.terminate()
        legacy_haiku_worker.wait(timeout=5)
        os.close(legacy_haiku_master)

        legacy_haiku_agents["scout"]["model"] = "claude-haiku-5-5"
        agents_path.write_text(json.dumps(legacy_haiku_agents, indent=2) + "\n", encoding="utf-8")
        mixed_haiku, mixed_haiku_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=legacy_haiku_env
        )
        mixed_haiku_output = read_pty(mixed_haiku, mixed_haiku_master, timeout=10)
        mixed_haiku.wait(timeout=5)
        os.close(mixed_haiku_master)
        require(mixed_haiku.returncode == 66 and "WORKER_AGENTS_INVALID" in mixed_haiku_output,
                "resume accepted an inconsistent Haiku role pair")

        agents_path.write_text(exact_agents_snapshot, encoding="utf-8")
        parent_model_path.write_text(exact_parent_model, encoding="utf-8")
        legacy_agents = {name: definition for name, definition in agents.items() if name != "scout"}
        for role in ("explorer", "log-analyzer", "test-triager"):
            legacy_agents[role] = {**legacy_agents[role], "model": "claude-haiku-4-5-20251001"}
        for role in ("implementer", "debugger"):
            legacy_agents[role] = {**legacy_agents[role], "model": "claude-sonnet-5"}
        for role in ("reviewer", "security-reviewer"):
            legacy_agents[role] = {**legacy_agents[role], "model": "claude-opus-5"}
        legacy_agents["long-horizon"] = {**legacy_agents["long-horizon"], "model": "claude-fable-5"}
        agents_path.write_text(json.dumps(legacy_agents, indent=2) + "\n", encoding="utf-8")
        (registration_dir / "runtime_schema_version").write_text("4\n", encoding="utf-8")
        (registration_dir / "health" / "agent_calls_by_role.json").unlink()

        # Published schema-2/3/4 sessions keep their alias-based model snapshots
        # and reviewer effort on resume; only schema-5 registrations use the
        # exact current roster.
        alias_by_model = {
            "claude-haiku-4-5-20251001": "haiku",
            "claude-sonnet-5": "sonnet",
            "claude-opus-5": "opus",
            "claude-fable-5": "fable",
        }
        alias_agents = {
            name: {**definition, "model": alias_by_model[definition["model"]]}
            for name, definition in legacy_agents.items()
        }
        alias_agents["reviewer"]["effort"] = "high"
        agents_path.write_text(json.dumps(alias_agents, indent=2) + "\n", encoding="utf-8")
        parent_model_path.write_text("opus\n", encoding="utf-8")

        alias_record = base / "alias snapshot resume record.json"
        alias_env = env.copy()
        alias_env["FAKE_CLAUDE_RECORD"] = str(alias_record)
        alias_env.pop("FAKE_CLAUDE_CHILD_PID")
        alias_worker, alias_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=alias_env
        )
        alias_output = read_pty(alias_worker, alias_master, needle="CODEX_PTY_WORKER_READY")
        require("CODEX_PTY_WORKER_READY" in alias_output, f"alias snapshot did not resume: {alias_output}")
        alias_ready_line = next(
            (line for line in alias_output.splitlines() if "CODEX_PTY_WORKER_READY " in line), ""
        )
        alias_ready = json.loads(alias_ready_line.split("CODEX_PTY_WORKER_READY ", 1)[1].strip())
        require(
            alias_ready["agent_models"]
            == {name: definition["model"] for name, definition in alias_agents.items()},
            "alias snapshot model roster drift",
        )
        require(
            "scout" not in alias_ready["agent_models"]
            and not (registration_dir / "health" / "agent_calls_by_role.json").exists(),
            "schema-4 resume required schema-5 role telemetry",
        )
        wait_for(alias_record)
        alias_observed = json.loads(alias_record.read_text(encoding="utf-8"))
        require(option_value(alias_observed["argv"], "--model") == "opus", "alias parent snapshot drift")
        require(
            json.loads(option_value(alias_observed["argv"], "--agents")) == alias_agents,
            "alias role snapshot drift",
        )
        alias_worker.terminate()
        alias_worker.wait(timeout=5)
        os.close(alias_master)

        tampered_legacy_agents = json.loads(json.dumps(alias_agents))
        tampered_legacy_agents["reviewer"]["model"] = "unexpected-model"
        agents_path.write_text(json.dumps(tampered_legacy_agents, indent=2) + "\n", encoding="utf-8")
        tampered_legacy_env = env.copy()
        tampered_legacy_env["FAKE_CLAUDE_RECORD"] = str(base / "tampered legacy roster record.json")
        tampered_legacy_env.pop("FAKE_CLAUDE_CHILD_PID")
        tampered_legacy, tampered_legacy_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=tampered_legacy_env
        )
        tampered_legacy_output = read_pty(tampered_legacy, tampered_legacy_master, timeout=10)
        tampered_legacy.wait(timeout=5)
        os.close(tampered_legacy_master)
        require(
            tampered_legacy.returncode == 66 and "WORKER_AGENTS_INVALID" in tampered_legacy_output,
            "schema-4 resume accepted a tampered legacy roster",
        )

        agents_path.write_text(json.dumps(legacy_agents, indent=2) + "\n", encoding="utf-8")
        parent_model_path.write_text(exact_parent_model, encoding="utf-8")

        wrong_thread_env = env.copy()
        wrong_thread_env["CODEX_THREAD_ID"] = "different-thread"
        wrong_thread_env["FAKE_CLAUDE_RECORD"] = str(base / "wrong-thread-record.json")
        wrong_thread_env.pop("FAKE_CLAUDE_CHILD_PID")
        wrong_thread, wrong_thread_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=wrong_thread_env
        )
        wrong_thread_output = read_pty(wrong_thread, wrong_thread_master, timeout=10)
        wrong_thread.wait(timeout=5)
        os.close(wrong_thread_master)
        require(
            wrong_thread.returncode == 77 and "CLAUDE_RESUME_OWNERSHIP_UNPROVEN" in wrong_thread_output,
            "another Codex thread resumed the worker",
        )

        parent_effort_path = home / ".codex/claude-pty-sessions" / worker_uuid / "parent_effort"
        parent_effort_value = parent_effort_path.read_text(encoding="utf-8")
        parent_effort_path.unlink()
        missing_effort_env = env.copy()
        missing_effort_env["FAKE_CLAUDE_RECORD"] = str(base / "missing-effort-record.json")
        missing_effort_env.pop("FAKE_CLAUDE_CHILD_PID")
        missing_effort, missing_effort_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=missing_effort_env
        )
        missing_effort_output = read_pty(missing_effort, missing_effort_master, timeout=10)
        missing_effort.wait(timeout=5)
        os.close(missing_effort_master)
        require(
            missing_effort.returncode == 77 and "CLAUDE_RESUME_EFFORT_MISSING" in missing_effort_output,
            "an effort-aware worker resumed without its pinned parent effort",
        )
        parent_effort_path.write_text(parent_effort_value, encoding="utf-8")
        parent_effort_path.chmod(0o600)

        resume_record = base / "resume record.json"
        resume_env = env.copy()
        resume_env.update(
            {
                "FAKE_CLAUDE_RECORD": str(resume_record),
                "CODEX_CLAUDE_PARENT_MODEL": "haiku",
                "CODEX_CLAUDE_SUBAGENT_MODEL": "opus",
            }
        )
        resume_env.pop("FAKE_CLAUDE_CHILD_PID")
        resumed, resumed_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=resume_env
        )
        resumed_output = read_pty(resumed, resumed_master, needle="CODEX_PTY_WORKER_READY")
        require("CODEX_PTY_WORKER_READY" in resumed_output, f"worker did not resume: {resumed_output}")
        resumed_ready_line = next(
            (line for line in resumed_output.splitlines() if "CODEX_PTY_WORKER_READY " in line), ""
        )
        resumed_ready = json.loads(resumed_ready_line.split("CODEX_PTY_WORKER_READY ", 1)[1].strip())
        require(resumed_ready["uuid"] == worker_uuid and resumed_ready["mode"] == "resume", "resume identity drift")
        wait_for(resume_record)
        resumed_observed = json.loads(resume_record.read_text(encoding="utf-8"))
        resumed_argv = resumed_observed["argv"]
        require(option_value(resumed_argv, "--resume") == worker_uuid, "Claude resume argument drift")
        require(
            option_value(resumed_argv, "--model") == "claude-sonnet-5-5",
            "resume ignored pinned parent model",
        )
        require(option_value(resumed_argv, "--effort") == "high", "resume ignored pinned parent effort")
        require(resumed_observed["subagent_model"] is None, "resume inherited a global subagent model")
        require(resumed_observed["effort_level"] is None, "resume inherited a global effort override")
        require(
            resumed_ready["runtime_schema"] == "4"
            and resumed_ready["context_state"] == "decision_required"
            and resumed_ready["context_compactions"] == 3,
            f"resume lifecycle state drift: {resumed_ready}",
        )
        require(resumed_ready["agent_models"] == {name: definition["model"] for name, definition in legacy_agents.items()}, "resume model roster drift")
        require(json.loads(option_value(resumed_argv, "--agents")) == legacy_agents, "resume ignored pinned roster snapshot")
        require(Path(option_value(resumed_argv, "--settings")) == settings_path, "resume settings snapshot drift")
        require(
            Path(option_value(resumed_argv, "--append-system-prompt-file")) == prompt_path,
            "resume prompt snapshot drift",
        )
        resumed.terminate()
        resumed.wait(timeout=5)
        os.close(resumed_master)

        other_record = base / "other worker record.json"
        other_child_record = base / "other worker child.pid"
        other_env = env.copy()
        other_env["FAKE_CLAUDE_RECORD"] = str(other_record)
        other_env["FAKE_CLAUDE_CHILD_PID"] = str(other_child_record)
        other_worker, other_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--idle"], cwd=repo, env=other_env
        )
        other_output = read_pty(other_worker, other_master, needle="CODEX_PTY_WORKER_READY")
        require("CODEX_PTY_WORKER_READY" in other_output, f"second worker did not become ready: {other_output}")
        wait_for(other_record)
        wait_for(other_child_record)
        other_child_pid = int(other_child_record.read_text(encoding="utf-8"))

        # Retirement targets only the named session. Another live Codex-owned
        # worker in the same root neither blocks it nor is affected by it.
        overlap_retire = subprocess.run(
            [zsh, str(RETIRE), str(repo), worker_uuid, "runtime-test"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(
            overlap_retire.returncode == 0,
            f"retirement was blocked by an unrelated live same-root worker: {overlap_retire}",
        )
        require(process_is_live(other_worker.pid), "retiring one session stopped another same-root worker")
        require(process_is_live(other_child_pid), "retiring one session stopped another worker's descendant")

        sleeper = subprocess.Popen(["sleep", "30"])
        # A live, unregistered process literally named `claude` rooted in the
        # same repository must survive the installation-wide kill switch.
        bystander = subprocess.Popen(
            [str(standalone_bin), "30"],
            cwd=repo,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            stopped = subprocess.run(
                [zsh, str(TOGGLE), "off", "--stop"], env=env, text=True, capture_output=True, check=False
            )
            require(stopped.returncode == 0, f"kill switch did not stop registered worker: {stopped.stderr}")
            other_worker.wait(timeout=5)
            wait_for_process_exit(other_child_pid)
            require(sleeper.poll() is None, "kill switch terminated an unrelated process")
            require(bystander.poll() is None, "kill switch targeted a standalone Claude by process name")
        finally:
            if other_worker.poll() is None:
                other_worker.terminate()
                other_worker.wait(timeout=5)
            os.close(other_master)
            for bystanding in (sleeper, bystander):
                if bystanding.poll() is None:
                    bystanding.terminate()
                    bystanding.wait(timeout=5)

        subprocess.run([zsh, str(TOGGLE), "on"], env=env, check=True, capture_output=True)
        retired = subprocess.run(
            [zsh, str(RETIRE), str(repo), worker_uuid, "runtime-test"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(retired.returncode == 0, f"dead worker could not be retired: {retired.stderr}")
        require("CODEX_PTY_WORKER_RETIRED" in retired.stdout, "retirement marker missing")

        retired_resume, retired_resume_master = start_pty(
            [zsh, str(LAUNCHER), str(repo), "--resume", worker_uuid], cwd=repo, env=env
        )
        retired_resume_output = read_pty(retired_resume, retired_resume_master, timeout=10)
        retired_resume.wait(timeout=5)
        os.close(retired_resume_master)
        require(
            retired_resume.returncode == 77 and "CLAUDE_RESUME_RETIRED" in retired_resume_output,
            "retired assignment resumed",
        )

        # Optional rotation is a custody transition, not an automatic response
        # to a counter. It requires process death and records explicit lineage attempts.
        rotation_repo = base / "rotation repo"
        rotation_repo.mkdir()
        subprocess.run([git, "init", "-q", "-b", "main", str(rotation_repo)], check=True)
        rotation_env = env.copy()
        rotation_env.pop("FAKE_CLAUDE_CHILD_PID", None)
        rotation_env["FAKE_CLAUDE_RECORD"] = str(base / "rotation record.json")
        rotation_worker, rotation_master = start_pty(
            [zsh, str(LAUNCHER), str(rotation_repo)], cwd=rotation_repo, env=rotation_env
        )
        rotation_output = read_pty(rotation_worker, rotation_master, needle="CODEX_PTY_WORKER_READY")
        rotation_ready = json.loads(
            next(line for line in rotation_output.splitlines() if "CODEX_PTY_WORKER_READY " in line)
            .split("CODEX_PTY_WORKER_READY ", 1)[1]
            .strip()
        )
        rotation_uuid = rotation_ready["uuid"]
        rotation_assignment = run_assign(zsh, rotation_repo, rotation_uuid, "rotation-task", rotation_env)
        require(rotation_assignment.returncode == 0, f"rotation fixture was not assigned: {rotation_assignment}")
        live_rotation = run_rotate(zsh, rotation_repo, rotation_uuid, "rotation-task", rotation_env)
        require(
            live_rotation.returncode == 75 and "CLAUDE_ROTATE_WORKER_STILL_LIVE" in live_rotation.stderr,
            "rotation ignored a live process group",
        )
        rotation_worker.terminate()
        rotation_worker.wait(timeout=5)
        os.close(rotation_master)

        rotated = run_rotate(zsh, rotation_repo, rotation_uuid, "rotation-task", rotation_env)
        require(rotated.returncode == 0, f"dead worker could not rotate: {rotated}")
        rotation_record = marker_payload(rotated, "CODEX_PTY_WORKER_ROTATED")
        require(
            rotation_record["state"] == "rotated_context"
            and rotation_record["attested"]["custody_returned"] is True,
            f"rotation record drift: {rotation_record}",
        )

        rotated_resume, rotated_resume_master = start_pty(
            [zsh, str(LAUNCHER), str(rotation_repo), "--resume", rotation_uuid],
            cwd=rotation_repo,
            env=rotation_env,
        )
        rotated_resume_output = read_pty(rotated_resume, rotated_resume_master, timeout=10)
        rotated_resume.wait(timeout=5)
        os.close(rotated_resume_master)
        require(
            rotated_resume.returncode == 77 and "CLAUDE_RESUME_RETIRED" in rotated_resume_output,
            "rotated UUID resumed",
        )

        successor_env = rotation_env.copy()
        successor_env["FAKE_CLAUDE_RECORD"] = str(base / "successor record.json")
        successor, successor_master = start_pty(
            [zsh, str(LAUNCHER), str(rotation_repo), "--successor-of", rotation_uuid],
            cwd=rotation_repo,
            env=successor_env,
        )
        successor_output = read_pty(successor, successor_master, needle="CODEX_PTY_WORKER_READY")
        successor_ready = json.loads(
            next(line for line in successor_output.splitlines() if "CODEX_PTY_WORKER_READY " in line)
            .split("CODEX_PTY_WORKER_READY ", 1)[1]
            .strip()
        )
        require(
            successor_ready["lineage_kind"] == "attempt"
            and successor_ready["predecessor_session_uuid"] == rotation_uuid
            and successor_ready["lineage_id"] == rotation_record["lineage_id"],
            f"successor lineage drift: {successor_ready}",
        )
        successor_assignment = run_assign(
            zsh, rotation_repo, str(successor_ready["uuid"]), "successor-task", successor_env
        )
        require(successor_assignment.returncode == 0, f"successor reservation was not assigned: {successor_assignment}")
        successor.terminate()
        successor.wait(timeout=5)
        os.close(successor_master)

        successor_uuid = successor_ready["uuid"]
        successor_registration = home / ".codex/claude-pty-sessions" / successor_uuid
        successor_resume_env = successor_env.copy()
        successor_resume_env["FAKE_CLAUDE_RECORD"] = str(base / "successor resume record.json")
        successor_resume, successor_resume_master = start_pty(
            [zsh, str(LAUNCHER), str(rotation_repo), "--resume", successor_uuid],
            cwd=rotation_repo,
            env=successor_resume_env,
        )
        successor_resume_output = read_pty(
            successor_resume, successor_resume_master, needle="CODEX_PTY_WORKER_READY"
        )
        successor_resume_ready = json.loads(
            next(line for line in successor_resume_output.splitlines() if "CODEX_PTY_WORKER_READY " in line)
            .split("CODEX_PTY_WORKER_READY ", 1)[1]
            .strip()
        )
        require(
            successor_resume_ready["lineage_kind"] == "attempt"
            and successor_resume_ready["predecessor_session_uuid"] == rotation_uuid
            and successor_resume_ready["lineage_id"] == rotation_record["lineage_id"],
            f"resumed successor lost lineage: {successor_resume_ready}",
        )
        successor_resume.terminate()
        successor_resume.wait(timeout=5)
        os.close(successor_resume_master)

        predecessor_path = successor_registration / "predecessor_session_uuid"
        lineage_path = successor_registration / "lineage_id"
        saved_predecessor = successor_registration / ".saved-predecessor"
        saved_lineage = successor_registration / ".saved-lineage"
        predecessor_path.rename(saved_predecessor)
        lineage_path.rename(saved_lineage)
        invalid_lineage, invalid_lineage_master = start_pty(
            [zsh, str(LAUNCHER), str(rotation_repo), "--resume", successor_uuid],
            cwd=rotation_repo,
            env=successor_resume_env,
        )
        invalid_lineage_output = read_pty(invalid_lineage, invalid_lineage_master, timeout=10)
        invalid_lineage.wait(timeout=5)
        os.close(invalid_lineage_master)
        saved_predecessor.rename(predecessor_path)
        saved_lineage.rename(lineage_path)
        require(
            invalid_lineage.returncode == 77 and "CLAUDE_RESUME_LINEAGE_INVALID" in invalid_lineage_output,
            "successor resumed after its complete lineage was removed",
        )

        successor_rotated = run_rotate(
            zsh, rotation_repo, successor_uuid, "successor-task", successor_env
        )
        require(successor_rotated.returncode == 0, f"successor assignment was not released: {successor_rotated}")

        retry, retry_master = start_pty(
            [zsh, str(LAUNCHER), str(rotation_repo), "--successor-of", rotation_uuid],
            cwd=rotation_repo,
            env=successor_env,
        )
        retry_output = read_pty(retry, retry_master, needle="CODEX_PTY_WORKER_READY")
        retry_ready = json.loads(
            next(line for line in retry_output.splitlines() if "CODEX_PTY_WORKER_READY " in line)
            .split("CODEX_PTY_WORKER_READY ", 1)[1]
            .strip()
        )
        require(
            retry_ready["uuid"] != successor_ready["uuid"]
            and retry_ready["lineage_kind"] == "attempt"
            and retry_ready["predecessor_session_uuid"] == rotation_uuid
            and retry_ready["lineage_id"] == rotation_record["lineage_id"],
            f"lineage retry drift: {retry_ready}",
        )
        retry.terminate()
        retry.wait(timeout=5)
        os.close(retry_master)

        off = subprocess.run([zsh, str(TOGGLE), "off"], env=env, text=True, capture_output=True, check=False)
        require(off.returncode == 0 and "transport is blocked" in off.stdout, "kill switch could not be enabled")
        blocked, blocked_master = start_pty([zsh, str(LAUNCHER), str(repo)], cwd=repo, env=env)
        blocked_output = read_pty(blocked, blocked_master, timeout=10)
        blocked.wait(timeout=5)
        os.close(blocked_master)
        require(blocked.returncode == 78 and "CLAUDE_AGENTS_DISABLED" in blocked_output, "kill switch did not block launch")

        no_thread_env = env.copy()
        no_thread_env.pop("CODEX_THREAD_ID")
        subprocess.run([zsh, str(TOGGLE), "on"], env=no_thread_env, check=True, capture_output=True)
        no_thread, no_thread_master = start_pty([zsh, str(LAUNCHER), str(repo)], cwd=repo, env=no_thread_env)
        no_thread_output = read_pty(no_thread, no_thread_master, timeout=10)
        no_thread.wait(timeout=5)
        os.close(no_thread_master)
        require(no_thread.returncode == 69 and "CODEX_THREAD_ID_MISSING" in no_thread_output, "thread preflight missing")

        # A published v0.1 schema-1 registration keeps its pinned single-model
        # behavior on resume instead of being silently migrated to schema 2.
        legacy_repo = base / "legacy schema repo"
        legacy_repo.mkdir()
        subprocess.run([git, "init", "-q", "-b", "main", str(legacy_repo)], check=True)
        legacy_uuid = str(uuid.uuid4())
        legacy_path_hash = hashlib.sha256(str(legacy_repo).encode()).hexdigest()
        legacy_thread_hash = hashlib.sha256(env["CODEX_THREAD_ID"].encode()).hexdigest()
        legacy_registration = home / ".codex/claude-pty-sessions" / legacy_uuid
        legacy_runtime = legacy_registration / "runtime"
        legacy_runtime.mkdir(parents=True, mode=0o700)
        legacy_fields = {
            "owner_kind": "codex-pty-worker",
            "root": str(legacy_repo),
            "path_hash": legacy_path_hash,
            "thread_hash": legacy_thread_hash,
            "session_uuid": legacy_uuid,
            "name": "legacy-schema-worker",
            "process_group": "999999",
            "created_at": "fixture",
            "runtime_schema_version": "1",
            "runtime_version": "0.1.0",
            "parent_model": "opus",
            "subagent_model": "haiku",
        }
        for field, value in legacy_fields.items():
            (legacy_registration / field).write_text(value + "\n", encoding="utf-8")
        legacy_settings = legacy_runtime / "worker-settings.json"
        legacy_prompt = legacy_runtime / "worker-system-prompt.txt"
        legacy_hook = legacy_runtime / "worker-subagent-contract.zsh"
        legacy_settings.write_text("{}\n", encoding="utf-8")
        legacy_prompt.write_text("legacy snapshot\n", encoding="utf-8")
        legacy_hook.write_text("#!/usr/bin/env zsh\nexit 0\n", encoding="utf-8")
        legacy_settings.chmod(0o600)
        legacy_prompt.chmod(0o600)
        legacy_hook.chmod(0o700)

        # A root-keyed lease from the previous layout stays usable by the one
        # session that recorded it, and resume migrates it to session keying.
        leases_dir = home / ".codex/claude-pty-leases"
        leases_dir.mkdir(parents=True, exist_ok=True)

        def write_lease(directory: Path, session: str, root: Path) -> None:
            directory.mkdir()
            for field, value in {
                "owner_pid": "999999",
                "process_start": "fixture",
                "process_group": "999999",
                "session_uuid": session,
                "root": str(root),
                "name": "legacy-schema-worker",
            }.items():
                (directory / field).write_text(value + "\n", encoding="utf-8")

        legacy_root_lease = leases_dir / legacy_path_hash
        write_lease(legacy_root_lease, legacy_uuid, legacy_repo)

        legacy_record = base / "legacy resume record.json"
        legacy_env = env.copy()
        legacy_env["FAKE_CLAUDE_RECORD"] = str(legacy_record)
        legacy_env["CODEX_CLAUDE_PARENT_MODEL"] = "sonnet"
        legacy_env["CODEX_CLAUDE_SUBAGENT_MODEL"] = "opus"
        legacy_env.pop("FAKE_CLAUDE_CHILD_PID")
        legacy_worker, legacy_master = start_pty(
            [zsh, str(LAUNCHER), str(legacy_repo), "--resume", legacy_uuid],
            cwd=legacy_repo,
            env=legacy_env,
        )
        legacy_output = read_pty(legacy_worker, legacy_master, needle="CODEX_PTY_WORKER_READY")
        require("CODEX_PTY_WORKER_READY" in legacy_output, f"schema-1 worker did not resume: {legacy_output}")
        legacy_ready_line = next(
            (line for line in legacy_output.splitlines() if "CODEX_PTY_WORKER_READY " in line), ""
        )
        legacy_ready = json.loads(legacy_ready_line.split("CODEX_PTY_WORKER_READY ", 1)[1].strip())
        require(legacy_ready["runtime_schema"] == "1", "legacy resume was silently migrated")
        require(
            Path(legacy_ready["lease"]) == leases_dir / legacy_uuid
            and (leases_dir / legacy_uuid).is_dir(),
            "resumed legacy session did not take a session-keyed lease",
        )
        require(not legacy_root_lease.exists(), "the owning session's root-keyed lease was not reclaimed")
        require(legacy_ready["agent_models"] == {"*": "haiku"}, "legacy model snapshot drift")
        require(legacy_ready["context_state"] == "unobserved_legacy", "legacy context was claimed fresh")
        legacy_gate = run_assign(zsh, legacy_repo, legacy_uuid, "legacy-task", legacy_env)
        require(
            legacy_gate.returncode == 0
            and marker_payload(legacy_gate, "CODEX_PTY_WORKER_ASSIGN")["context_state"]
            == "unobserved_legacy",
            "legacy session lost productive reuse or was claimed fresh",
        )
        wait_for(legacy_record)
        legacy_observed = json.loads(legacy_record.read_text(encoding="utf-8"))
        legacy_argv = legacy_observed["argv"]
        require(option_value(legacy_argv, "--model") == "opus", "legacy parent snapshot drift")
        require(legacy_observed["subagent_model"] == "haiku", "legacy subagent snapshot drift")
        require(legacy_observed["effort_level"] is None, "legacy resume inherited a global effort override")
        require("--effort" not in legacy_argv, "legacy resume received a new effort policy")
        require(legacy_observed["disable_explore_plan"] is None, "legacy built-in routing changed")
        require("--agents" not in legacy_argv, "legacy resume received a schema-2 roster")
        legacy_worker.terminate()
        legacy_worker.wait(timeout=5)
        os.close(legacy_master)

        # A root-keyed lease naming a different session is neither a barrier to
        # an explicitly unreserved diagnostic launch in that root nor something
        # that launch may reclaim. A normal launch is correctly blocked here by
        # the deliberately orphaned active assignment above.
        decoy_uuid = str(uuid.uuid4())
        write_lease(legacy_root_lease, decoy_uuid, legacy_repo)
        decoy_env = env.copy()
        decoy_env["FAKE_CLAUDE_RECORD"] = str(base / "decoy record.json")
        decoy_env.pop("FAKE_CLAUDE_CHILD_PID")
        decoy_worker, decoy_master = start_pty(
            [zsh, str(LAUNCHER), str(legacy_repo), "--idle"], cwd=legacy_repo, env=decoy_env
        )
        decoy_output = read_pty(decoy_worker, decoy_master, needle="CODEX_PTY_WORKER_READY")
        require(
            "CODEX_PTY_WORKER_READY" in decoy_output,
            f"a root-keyed lease owned by another session blocked an idle launch: {decoy_output}",
        )
        require(
            legacy_root_lease.is_dir()
            and (legacy_root_lease / "session_uuid").read_text(encoding="utf-8").strip() == decoy_uuid,
            "a new launch reclaimed a lease belonging to another session",
        )
        decoy_worker.terminate()
        decoy_worker.wait(timeout=5)
        os.close(decoy_master)

        agent_dir = repo / ".codex/agents"
        dry_run = subprocess.run(
            [zsh, str(SETUP), "--target", "project", "--root", str(repo)],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(dry_run.returncode == 0 and "DRY_RUN: no files written" in dry_run.stdout, "native setup dry run failed")
        expected_native_models = {
            "source_explorer": "gpt-5.6-luna",
            "scout": "gpt-5.6-luna",
            "test_runner": "gpt-5.6-luna",
            "mech_executor": "gpt-5.6-terra",
            "reviewer": "gpt-5.6-terra",
            "security_reviewer": "gpt-5.6-sol",
        }
        for role, model in expected_native_models.items():
            require(f"{role}.toml (model={model})" in dry_run.stdout, f"dry-run model drift: {role}")
        require(not agent_dir.exists(), "native setup dry run wrote configuration")
        override_preview = subprocess.run(
            [
                zsh,
                str(SETUP),
                "--target",
                "project",
                "--root",
                str(repo),
                "--model",
                "uniform-model",
                "--role-model",
                "reviewer=review-model",
            ],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(override_preview.returncode == 0, f"native override preview failed: {override_preview.stderr}")
        require("reviewer.toml (model=review-model)" in override_preview.stdout, "role override lost precedence")
        for role in expected_native_models.keys() - {"reviewer"}:
            require(f"{role}.toml (model=uniform-model)" in override_preview.stdout, f"uniform override drift: {role}")
        applied = subprocess.run(
            [zsh, str(SETUP), "--target", "project", "--root", str(repo), "--apply", "--yes"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(applied.returncode == 0, f"native setup apply failed: {applied.stderr}")
        installed = sorted(path.name for path in agent_dir.glob("*.toml"))
        require(
            installed == [
                "mech_executor.toml",
                "reviewer.toml",
                "scout.toml",
                "security_reviewer.toml",
                "source_explorer.toml",
                "test_runner.toml",
            ],
            f"unexpected native role set: {installed}",
        )
        installed_native_models = {
            path.stem: re.search(
                r'^model = "([^"]+)"$', path.read_text(encoding="utf-8"), re.MULTILINE
            ).group(1)
            for path in agent_dir.glob("*.toml")
        }
        require(installed_native_models == expected_native_models, f"native default model map drift: {installed_native_models}")

        # Additive updates preserve an old regular five-role installation and
        # install only the newly introduced scout profile.
        legacy_native_repo = base / "legacy native setup"
        legacy_native_agents = legacy_native_repo / ".codex/agents"
        legacy_native_agents.mkdir(parents=True)
        for role in expected_native_models.keys() - {"scout"}:
            (legacy_native_agents / f"{role}.toml").write_text(
                f'name = "{role}"\nmodel = "preserved-old-model"\n', encoding="utf-8"
            )
        additive = subprocess.run(
            [zsh, str(SETUP), "--target", "project", "--root", str(legacy_native_repo), "--add-missing", "--apply", "--yes"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(additive.returncode == 0 and "Installed 1 native Codex role files" in additive.stdout, f"additive native setup failed: {additive.stderr}")
        require(
            (legacy_native_agents / "scout.toml").exists()
            and 'model = "gpt-5.6-luna"' in (legacy_native_agents / "scout.toml").read_text(encoding="utf-8")
            and 'model = "preserved-old-model"' in (legacy_native_agents / "reviewer.toml").read_text(encoding="utf-8"),
            "additive native setup did not preserve old roles or add scout",
        )
        (legacy_native_agents / "scout.toml").unlink()
        (legacy_native_agents / "scout.toml").symlink_to("missing-target")
        unsafe_additive = subprocess.run(
            [zsh, str(SETUP), "--target", "project", "--root", str(legacy_native_repo), "--add-missing", "--apply", "--yes"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(unsafe_additive.returncode == 73 and "UNSAFE_COLLISION" in unsafe_additive.stderr, "additive setup accepted a symlink collision")

        trusted_applied = subprocess.run(
            [zsh, str(SETUP), "--target", "user", "--apply", "--yes"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(trusted_applied.returncode == 0, f"trusted native setup failed: {trusted_applied.stderr}")
        trusted_agent_dir = home / ".codex/agents"
        require(
            sorted(path.name for path in trusted_agent_dir.glob("*.toml")) == installed,
            "trusted native role set drift",
        )

        project_source_profile = agent_dir / "source_explorer.toml"
        project_source_text = project_source_profile.read_text(encoding="utf-8")
        project_source_profile.write_text(
            project_source_text.replace('model = "gpt-5.6-luna"', 'model = "untrusted-project-model"'),
            encoding="utf-8",
        )

        fake_codex = base / "fake codex"
        write_fake_codex(fake_codex)
        codex_record = base / "native codex record.json"
        native_env = env.copy()
        native_env["CODEX_NATIVE_EXECUTABLE"] = str(fake_codex)
        native_env["FAKE_CODEX_RECORD"] = str(codex_record)
        source_task = "inspect the bounded source path"
        isolated_source = subprocess.run(
            [zsh, str(NATIVE_RUNNER), "source_explorer", str(repo)],
            cwd=repo,
            env=native_env,
            input=source_task,
            text=True,
            capture_output=True,
            check=False,
        )
        require(isolated_source.returncode == 0, f"isolated source launch failed: {isolated_source.stderr}")
        require("CODEX_NATIVE_ISOLATED_START role=source_explorer sandbox=read-only" in isolated_source.stderr, "isolated source marker drift")
        source_record = json.loads(codex_record.read_text(encoding="utf-8"))
        source_argv = source_record["argv"]
        require(source_argv[0] == "exec", "isolated native launcher did not use codex exec")
        require(option_value(source_argv, "--sandbox") == "read-only", "source explorer sandbox was not enforced")
        require(option_value(source_argv, "--model") == "gpt-5.6-luna", "source explorer model drift")
        project_source_profile.write_text(project_source_text, encoding="utf-8")
        require(option_value(source_argv, "--cd") == str(repo), "isolated native root drift")
        for option in ("--ephemeral", "--ignore-user-config"):
            require(option in source_argv, f"isolated native option missing: {option}")
        for feature in ("multi_agent", "apps", "hooks"):
            require(
                any(source_argv[index : index + 2] == ["--disable", feature] for index in range(len(source_argv) - 1)),
                f"isolated native feature remains enabled: {feature}",
            )
        configs = [
            source_argv[index + 1]
            for index, value in enumerate(source_argv[:-1])
            if value in ("--config", "-c")
        ]
        require('approval_policy="never"' in configs, "isolated native approval policy drift")
        require('web_search="disabled"' in configs, "isolated native web search remains enabled")
        require("mcp_servers={}" in configs, "isolated native MCP surface was not cleared")
        require(
            any(value.startswith("developer_instructions=") and "Boundary:" in value for value in configs),
            "isolated native role instructions were not promoted",
        )
        require(source_record["stdin"] == source_task, "native task did not remain stdin-only")
        require(source_task not in " ".join(source_argv), "native task leaked into process arguments")

        isolated_scout = subprocess.run(
            [zsh, str(NATIVE_RUNNER), "scout", str(repo)],
            cwd=repo,
            env=native_env,
            input="inspect bounded local operational facts",
            text=True,
            capture_output=True,
            check=False,
        )
        require(isolated_scout.returncode == 0, f"isolated scout launch failed: {isolated_scout.stderr}")
        scout_record = json.loads(codex_record.read_text(encoding="utf-8"))
        require(
            option_value(scout_record["argv"], "--sandbox") == "read-only"
            and option_value(scout_record["argv"], "--model") == "gpt-5.6-luna",
            "isolated scout route drift",
        )

        isolated_writer = subprocess.run(
            [zsh, str(NATIVE_RUNNER), "mech_executor", str(repo)],
            cwd=repo,
            env=native_env,
            input="make one bounded local edit",
            text=True,
            capture_output=True,
            check=False,
        )
        require(isolated_writer.returncode == 0, f"isolated writer launch failed: {isolated_writer.stderr}")
        writer_record = json.loads(codex_record.read_text(encoding="utf-8"))
        require(option_value(writer_record["argv"], "--sandbox") == "workspace-write", "writer sandbox was not bounded")

        source_profile = trusted_agent_dir / "source_explorer.toml"
        source_profile_text = source_profile.read_text(encoding="utf-8")
        source_profile.write_text(source_profile_text.replace('sandbox_mode = "read-only"', 'sandbox_mode = "workspace-write"'), encoding="utf-8")
        broadened_source = subprocess.run(
            [zsh, str(NATIVE_RUNNER), "source_explorer", str(repo)],
            cwd=repo,
            env=native_env,
            input="inspect source",
            text=True,
            capture_output=True,
            check=False,
        )
        require(
            broadened_source.returncode == 78 and "NATIVE_ROLE_SANDBOX_MISMATCH" in broadened_source.stderr,
            "isolated native launcher accepted a broadened source profile",
        )
        source_profile.write_text(source_profile_text, encoding="utf-8")

        source_profile.write_text(
            source_profile_text.replace('model_reasoning_effort = "medium"', 'model_reasoning_effort = "low"'),
            encoding="utf-8",
        )
        drifted_source = subprocess.run(
            [zsh, str(NATIVE_RUNNER), "source_explorer", str(repo)],
            cwd=repo,
            env=native_env,
            input="inspect source",
            text=True,
            capture_output=True,
            check=False,
        )
        require(
            drifted_source.returncode == 78 and "NATIVE_ROLE_PROFILE_CONTRACT_MISMATCH" in drifted_source.stderr,
            "isolated native launcher accepted a drifted trusted role contract",
        )
        source_profile.write_text(source_profile_text, encoding="utf-8")

        unsupported_native = subprocess.run(
            [zsh, str(NATIVE_RUNNER), "unknown_role", str(repo)],
            cwd=repo,
            env=native_env,
            input="inspect source",
            text=True,
            capture_output=True,
            check=False,
        )
        require(
            unsupported_native.returncode == 64 and "NATIVE_ROLE_UNSUPPORTED" in unsupported_native.stderr,
            "isolated native launcher accepted an unknown role",
        )
        before = {path.name: path.read_bytes() for path in agent_dir.glob("*.toml")}
        collision = subprocess.run(
            [zsh, str(SETUP), "--target", "project", "--root", str(repo), "--apply", "--yes"],
            cwd=repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(collision.returncode == 73 and "REFUSING_TO_OVERWRITE" in collision.stderr, "native setup overwrote a collision")
        after = {path.name: path.read_bytes() for path in agent_dir.glob("*.toml")}
        require(before == after, "native role content changed after collision")

        symlink_repo = base / "symlink collision repo"
        symlink_repo.mkdir()
        subprocess.run([git, "init", "-q", "-b", "main", str(symlink_repo)], check=True)
        symlink_agent_dir = symlink_repo / ".codex/agents"
        symlink_agent_dir.mkdir(parents=True)
        dangling = symlink_agent_dir / "source_explorer.toml"
        dangling.symlink_to("missing-target.toml")
        symlink_collision = subprocess.run(
            [zsh, str(SETUP), "--target", "project", "--root", str(symlink_repo), "--apply", "--yes"],
            cwd=symlink_repo,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        require(
            symlink_collision.returncode == 73 and "UNSAFE_COLLISION" in symlink_collision.stderr,
            "native setup did not refuse a dangling symlink",
        )
        require(dangling.is_symlink() and os.readlink(dangling) == "missing-target.toml", "dangling symlink changed")
        require(
            sorted(path.name for path in symlink_agent_dir.iterdir()) == ["source_explorer.toml"],
            "dangling-symlink collision produced a partial setup",
        )

        concurrent_repo = base / "concurrent setup repo"
        concurrent_repo.mkdir()
        subprocess.run([git, "init", "-q", "-b", "main", str(concurrent_repo)], check=True)
        common_setup = [zsh, str(SETUP), "--target", "project", "--root", str(concurrent_repo), "--apply", "--yes"]
        first_setup = subprocess.Popen(
            [*common_setup, "--model", "cheap-a"],
            cwd=concurrent_repo,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        second_setup = subprocess.Popen(
            [*common_setup, "--model", "cheap-b"],
            cwd=concurrent_repo,
            env=env,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        first_output = first_setup.communicate(timeout=10)
        second_output = second_setup.communicate(timeout=10)
        outcomes = [first_setup.returncode, second_setup.returncode]
        require(outcomes.count(0) == 1 and all(code in (0, 73, 75) for code in outcomes), f"concurrent setup outcomes: {outcomes} {first_output} {second_output}")
        concurrent_agent_dir = concurrent_repo / ".codex/agents"
        concurrent_roles = sorted(concurrent_agent_dir.glob("*.toml"))
        require(len(concurrent_roles) == 6, "concurrent setup left a partial role set")
        installed_models = {
            re.search(r'^model = "([^"]+)"$', path.read_text(encoding="utf-8"), re.MULTILINE).group(1)
            for path in concurrent_roles
        }
        require(installed_models in ({"cheap-a"}, {"cheap-b"}), f"concurrent setup mixed models: {installed_models}")
        require(
            not (concurrent_agent_dir / ".codex-claude-orchestrator-install.lock").exists(),
            "concurrent setup left its destination lock",
        )

    print("runtime invariants: PASS")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as exc:
        print(f"runtime invariants: FAIL: {exc}", file=sys.stderr)
        raise SystemExit(1)
