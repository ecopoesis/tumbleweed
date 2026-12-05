"""The test-only peer of the NixOS VM test (S27, D33): a client of the installed broker that
stands in for the shell, so that a sandboxed run, a write run and an undo can be driven where no
program of the package drives one.

It is a **shell's side of the protocol and nothing more**: it connects as the user, takes the
broker's `ShowPrompt`, acknowledges it and answers `AnswerPrompt` on its own connection, the only
one the broker accepts. It grants nothing the broker has not asked it about, and it denies every
prompt but the one it was told to expect (so a run that fell back to "go ahead without undo" is
denied and fails the test, not passed). It is built into the VM test derivation and nowhere else:
the package, the module and the image have no way to grant without a prompt (D33 (7)).

Each command prints one JSON object on stdout for the test script to assert on.
"""

import argparse
import asyncio
import base64
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Final, final

from tumbleweed.broker.client import BrokerClient, BrokerRefused
from tumbleweed.core.ids import RunId, SnapshotId
from tumbleweed.core.types import JsonValue
from tumbleweed.ipc.broker_messages import (
    RunResult,
    WriteAccess,
)
from tumbleweed.ipc.connection import Connection
from tumbleweed.ipc.errors import ErrorCode, RequestRefused
from tumbleweed.ipc.messages import RequestBody, Response, ResponseBody
from tumbleweed.ipc.prompt_messages import (
    AllowDecision,
    AnswerPrompt,
    ClosePrompt,
    DenyDecision,
    PromptClosed,
    PromptShown,
    ShowPrompt,
)
from tumbleweed.ipc.sockdir import SocketDirectory
from tumbleweed.shell.viewmodel.terminal import (
    child_environment,
    current_account,
    login_argv,
    resolve_target,
)

SOCKET_NAME: Final = "broker"
SYSTEMCTL: Final = "systemctl"


@final
class ScriptedShell:
    """The shell's request handler: records each prompt and answers it as the user was said to."""

    def __init__(self, allow_write: str | None, *, allow_any: bool = False) -> None:
        self._allow_write = allow_write
        self._allow_any = allow_any
        self.shown: list[ShowPrompt] = []
        self.answers: list[str] = []
        self._tasks: set[asyncio.Task[None]] = set()

    async def __call__(self, request: RequestBody, connection: Connection, /) -> ResponseBody:
        match request:
            case ShowPrompt():
                self.shown.append(request)
                answer = asyncio.get_running_loop().create_task(self._answer(request, connection))
                self._tasks.add(answer)
                answer.add_done_callback(self._tasks.discard)
                return PromptShown(kind="prompt_shown")
            case ClosePrompt():
                return PromptClosed(kind="prompt_closed")
            case _:
                raise RequestRefused(ErrorCode.UNSUPPORTED_REQUEST, "not a shell request")

    def _decide(self, access: object) -> AllowDecision | DenyDecision:
        if isinstance(access, WriteAccess) and (
            self._allow_any or access.path == self._allow_write
        ):
            return AllowDecision(kind="allow", scope="task", picked=None)
        return DenyDecision(kind="deny", reason="user_denied")

    async def _answer(self, shown: ShowPrompt, connection: Connection) -> None:
        decision = self._decide(shown.access)
        await connection.call(
            AnswerPrompt(kind="answer_prompt", prompt=shown.prompt, decision=decision), Response
        )
        self.answers.append(decision.kind)

    def prompts(self) -> JsonValue:
        return [
            {
                "access": shown.access.kind,
                "path": shown.access.path if isinstance(shown.access, WriteAccess) else None,
                "scopes": list(shown.scopes),
            }
            for shown in self.shown
        ]


async def connect(shell: ScriptedShell) -> BrokerClient:
    directory = SocketDirectory.from_environment(dict(os.environ), create=False)
    return await BrokerClient.connect(directory.socket_path(SOCKET_NAME), handler=shell)


def decoded(text: str) -> str:
    return base64.b64decode(text).decode("utf-8", errors="replace")


def run_summary(result: RunResult) -> dict[str, JsonValue]:
    return {
        "exit_code": result.exit_code,
        "termination": result.termination,
        "stdout": decoded(result.stdout),
        "stderr": decoded(result.stderr),
        "unenforced": list(result.unenforced),
        "landlock": result.landlock,
        "network": result.network,
        "mounted_grants": result.mounted_grants,
    }


def systemctl(*arguments: str) -> str:
    done = subprocess.run(  # noqa: S603  (a fixed argv, no shell; the test's own tool)
        [SYSTEMCTL, "--user", *arguments, "--no-pager"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return done.stdout


def holds_the_probe(group: str) -> bool:
    """Whether a process of the cgroup `group` runs `PROBE_CODE`: the scope of *this* run, not the
    launcher's own probe scope (which has limits of its own and a moment's life)."""
    try:
        pids = Path(f"/sys/fs/cgroup{group}/cgroup.procs").read_text().split()
    except OSError:
        return False
    for pid in pids:
        try:
            if b"unix-socket" in Path(f"/proc/{pid}/cmdline").read_bytes():
                return True
        except OSError:
            continue
    return False


async def watch_scope() -> dict[str, JsonValue]:
    """The systemd scope of the run in progress and the limits it carries (polled: the run starts
    when the broker has made its snapshot and policy)."""
    for _ in range(80):
        listing = systemctl("list-units", "--type=scope", "--plain", "--no-legend")
        units = [line.split()[0] for line in listing.splitlines() if line.startswith("run-")]
        for unit in units:
            properties = systemctl(
                "show",
                unit,
                "-p",
                "MemoryMax",
                "-p",
                "TasksMax",
                "-p",
                "CPUQuotaPerSecUSec",
                "-p",
                "ControlGroup",
            )
            found: dict[str, JsonValue] = {}
            for line in properties.splitlines():
                name, separator, value = line.partition("=")
                if separator:
                    found[name] = value
            group = found.get("ControlGroup")
            if isinstance(group, str) and holds_the_probe(group):
                return {"unit": unit, "properties": found}
        await asyncio.sleep(0.25)
    return {"unit": None}


PROBE_CODE: Final = (
    "import time\n"
    "status = open('/proc/self/status').read().splitlines()\n"
    "print([line for line in status if line.startswith(('Seccomp:', 'NoNewPrivs:'))])\n"
    # The sandbox's own filter (the launcher's), not the unit's: no Unix socket can be made.
    "import socket\n"
    "try:\n"
    "    socket.socket(socket.AF_UNIX)\n"
    "    print('unix-socket: allowed')\n"
    "except OSError as error:\n"
    "    print('unix-socket: denied', error.errno)\n"
    "time.sleep(6)\n"
)

# A run that forks until the kernel says no: the scope's TasksMax is enforced by behaviour.
FORK_CODE: Final = (
    "import os, time\n"
    "children = []\n"
    "error = None\n"
    "for _ in range(400):\n"
    "    try:\n"
    "        pid = os.fork()\n"
    "    except OSError as caught:\n"
    "        error = caught.errno\n"
    "        break\n"
    "    if pid == 0:\n"
    "        time.sleep(30)\n"
    "        os._exit(0)\n"
    "    children.append(pid)\n"
    "print('forked', len(children), 'error', error)\n"
    "for pid in children:\n"
    "    os.kill(pid, 9)\n"
)


async def sandbox() -> dict[str, JsonValue]:
    """One sandboxed run through the installed broker, and the proof of its limits."""
    shell = ScriptedShell(allow_write=None)
    async with await connect(shell) as client:
        task = (await client.start_task()).task
        run = asyncio.create_task(
            client.run_in_sandbox(task, RunId.new(), ("python3", "-I", "-c", PROBE_CODE))
        )
        scope = await watch_scope()
        result = await run
        forked = await client.run_in_sandbox(
            task, RunId.new(), ("python3", "-I", "-c", FORK_CODE), wall_seconds=60
        )
        await client.end_task(task)
    return {
        "run": run_summary(result),
        "scope": scope,
        "fork": run_summary(forked),
        "prompts": shell.prompts(),
    }


def edit_code(directory: str) -> str:
    return (
        "import os\n"
        f"d = {directory!r}\n"
        "open(os.path.join(d, 'a.txt'), 'w').write('CHANGED')\n"
        "os.unlink(os.path.join(d, 'sub', 'b.txt'))\n"
        "open(os.path.join(d, 'new.txt'), 'w').write('new')\n"
    )


def write_code(directory: str) -> str:
    return f"open({directory!r} + '/a.txt', 'w').write('DENIED WRITE')\n"


async def write_undo(directory: str, denied: str) -> dict[str, JsonValue]:
    """A write run on `directory` (the user allows it) and the undo of it; a write grant on
    `denied` (the user does not) and a run that tries to write there anyway."""
    shell = ScriptedShell(allow_write=directory)
    async with await connect(shell) as client:
        task = (await client.start_task()).task
        # The place the user refuses first: the run that tries to write there anyway has no
        # write grant at all, so it takes no snapshot the undo below could pick.
        refused = await client.request_write(task, RunId.new(), denied, "edit the other project")
        tried = await client.run_in_sandbox(
            task, RunId.new(), ("python3", "-I", "-c", write_code(denied))
        )
        granted = await client.request_write(task, RunId.new(), directory, "edit the project")
        written = await client.run_in_sandbox(
            task, RunId.new(), ("python3", "-I", "-c", edit_code(directory))
        )
        listed = (await client.list_snapshots()).snapshots
        undone = await client.undo_last_change(task)
        await client.end_task(task)
    return {
        "granted": granted.granted,
        "refused": refused.granted,
        "write_run": run_summary(written),
        "denied_write_run": run_summary(tried),
        "snapshot": str(undone.snapshot),
        "listed": [str(info.snapshot) for info in listed],
        "undo": {"paths": undone.paths, "written": undone.written, "removed": undone.removed},
        "answers": list(shell.answers),
        "prompts": shell.prompts(),
    }


async def hidden(paths: Sequence[str]) -> dict[str, JsonValue]:
    """A write grant on each of `paths`, with a shell that would say yes to any of them: the
    broker must refuse before it asks (the prompts shown stay empty)."""
    results: list[JsonValue] = []
    shell = ScriptedShell(allow_write=None, allow_any=True)
    async with await connect(shell) as client:
        task = (await client.start_task()).task
        for path in paths:
            try:
                outcome = await client.request_write(task, RunId.new(), path, "a persistence path")
            except BrokerRefused as refused:  # refused outright is a refusal too
                results.append(
                    {
                        "path": path,
                        "granted": False,
                        "refused": refused.reason,
                        "message": refused.message,
                    }
                )
            else:
                results.append(
                    {"path": path, "granted": outcome.granted, "message": outcome.message}
                )
        await client.end_task(task)
    return {"results": results, "prompts": shell.prompts()}


def terminal(pid: int) -> dict[str, JsonValue]:
    """What a terminal of the shell `pid` gets: its environment as `child_environment` builds it
    from the shell's own, and the `PATH` and `python3` a login shell of it finds."""
    raw = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
    source = dict(item.decode().split("=", 1) for item in raw if item and b"=" in item)
    target = resolve_target(current_account())
    environment = child_environment(source, target)
    argv = (*login_argv(target, environment), "-c", 'printf "%s\\n" "$PATH"; command -v python3')
    done = subprocess.run(  # noqa: S603  (the shell's own argv for a terminal, plus -c)
        argv, capture_output=True, text=True, timeout=30, check=False
    )
    path, _, python = done.stdout.partition("\n")
    return {
        "shell_path": source.get("PATH", ""),
        "terminal_path": path,
        "terminal_python": python.strip(),
        "status": done.returncode,
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="peer")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sandbox")
    write = commands.add_parser("write-undo")
    write.add_argument("directory")
    write.add_argument("denied")
    commands.add_parser("snapshot-id")
    persistence = commands.add_parser("hidden")
    persistence.add_argument("paths", nargs="+")
    shell = commands.add_parser("terminal")
    shell.add_argument("pid", type=int)
    args = parser.parse_args(argv)
    match args.command:
        case "sandbox":
            out = asyncio.run(sandbox())
        case "hidden":
            out = asyncio.run(hidden(args.paths))
        case "snapshot-id":
            out = {"id": str(SnapshotId.new())}
        case "write-undo":
            out = asyncio.run(write_undo(args.directory, args.denied))
        case _:
            out = terminal(args.pid)
    sys.stdout.write(json.dumps(out) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
