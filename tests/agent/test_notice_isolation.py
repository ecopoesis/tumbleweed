"""A tripwire for #167: the user's notices about tool grants come from the broker alone.

A static check of Python is not a security boundary (the wire is: only the shell serves
`ShowNotice`, and the broker refuses it, tested in `tests/broker/test_grant_notices.py`). What it
holds: nothing of the agent, the model's tools included, names a notice message or the broker's
notice interface, and only the broker's service, shell prompts and daemon send one.
"""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src" / "tumbleweed"
NAMES = {
    "ShowNotice",
    "NoticeShown",
    "GrantNoticeReason",
    "NoticeInterface",
    "NoticeReason",
    "ToolNotice",
    "tool_grant_notices",
}
MAY_NAME_THEM = {
    "ipc/prompt_messages.py",
    "ipc/messages.py",
    "broker/policy.py",
    "broker/prompts.py",
    "broker/shellprompts.py",
    "broker/service.py",
    "broker/daemon.py",
    "broker/__init__.py",
    "shell/broker_prompts.py",
    "shell/notice_chrome.py",
    "shell/viewmodel/notices.py",
}


def names_in(tree: ast.Module) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            found.add(node.attr)
        elif isinstance(node, ast.alias):
            found.add(node.name.split(".")[-1])
    return found


def test_only_the_brokers_modules_and_the_shells_end_name_a_notice() -> None:
    offenders = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        if names_in(ast.parse(path.read_text(encoding="utf-8"))) & NAMES
    } - MAY_NAME_THEM

    assert offenders == set()


def test_nothing_of_the_agent_names_one() -> None:
    offenders = {
        path.relative_to(SRC).as_posix()
        for path in (SRC / "agent").rglob("*.py")
        if names_in(ast.parse(path.read_text(encoding="utf-8"))) & NAMES
    }

    assert offenders == set()


def test_only_the_service_calls_notify() -> None:
    callers = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if path.parts[len(SRC.parts)] in {"agent", "broker", "ipc", "shell", "ui"}
        and isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "notify"
    }

    assert callers == {"broker/service.py"}
