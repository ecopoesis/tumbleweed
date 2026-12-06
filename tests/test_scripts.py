"""scripts/test-linux runs exactly the image it built, with exactly the flags of ARCHITECTURE 11.

A stub `docker` on PATH records its arguments, so that this runs without Docker (and inside the
container, where there is none).
"""

import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "test-linux"

STUB = """#!/bin/bash
sub="$1"
printf '%s\\n' "$@" > "$STUB_DIR/$sub.args"
case "$sub" in
  build)
    [ -z "${STUB_BUILD_EXIT:-}" ] || exit "$STUB_BUILD_EXIT"
    while [ "$#" -gt 0 ]; do
      if [ "$1" = "--iidfile" ]; then
        printf '%s' "$STUB_IMAGE_ID" > "$2"
        printf '%s' "$2" > "$STUB_DIR/iidfile.path"
      fi
      shift
    done ;;
  run) exit "${STUB_RUN_EXIT:-0}" ;;
esac
"""

# ARCHITECTURE section 11, verbatim.
EXPECTED_RUN_FLAGS = [
    "run",
    "--rm",
    "--security-opt",
    "seccomp=unconfined",
    "--security-opt",
    "apparmor=unconfined",
    "--security-opt",
    "systempaths=unconfined",
    "--device",
    "/dev/net/tun",
    "--env",
    "TUMBLEWEED_CI",
    "--env",
    "TUMBLEWEED_SHARD",
]


@pytest.fixture
def stub_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "bin"
    directory.mkdir()
    docker = directory / "docker"
    docker.write_text(STUB)
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    return directory


def run_script(
    stub_dir: Path, *args: str, image_id: str = "sha256:" + "a" * 64, **env: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  (argv list, no shell)
        [str(SCRIPT), *args],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={
            "PATH": f"{stub_dir}:/usr/bin:/bin",
            "STUB_DIR": str(stub_dir),
            "STUB_IMAGE_ID": image_id,
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),  # noqa: S108  (fallback for mktemp)
            **env,
        },
    )


def recorded(stub_dir: Path, subcommand: str) -> list[str]:
    return (stub_dir / f"{subcommand}.args").read_text().splitlines()


def test_it_runs_the_exact_image_id_it_built_with_the_architecture_flags(stub_dir: Path) -> None:
    image_id = "sha256:" + "b" * 64

    result = run_script(stub_dir, "uv", "run", "pytest", "-k", "x", image_id=image_id)

    assert result.returncode == 0, result.stderr
    assert recorded(stub_dir, "run") == [
        *EXPECTED_RUN_FLAGS,
        image_id,
        "uv",
        "run",
        "pytest",
        "-k",
        "x",
    ]


def test_the_build_writes_an_iidfile_and_applies_no_tag(stub_dir: Path) -> None:
    run_script(stub_dir)

    build = recorded(stub_dir, "build")
    assert build[0] == "build"
    assert "--iidfile" in build
    assert "--tag" not in build
    assert "-t" not in build
    assert not any(arg.startswith("--tag=") for arg in build)
    assert build[-1] == "."


def test_the_default_command_is_the_images_own(stub_dir: Path) -> None:
    run_script(stub_dir)

    assert recorded(stub_dir, "run")[-1] == "sha256:" + "a" * 64  # no command: the image's CMD


def test_two_runs_with_different_builds_each_use_their_own_image(stub_dir: Path) -> None:
    """The point of the iidfile: concurrent worktrees must not share a mutable tag."""
    run_script(stub_dir, image_id="sha256:" + "1" * 64)
    first = recorded(stub_dir, "run")
    run_script(stub_dir, image_id="sha256:" + "2" * 64)
    second = recorded(stub_dir, "run")

    assert "sha256:" + "1" * 64 in first
    assert "sha256:" + "2" * 64 in second
    assert not any(arg.startswith("tumbleweed") for arg in [*first, *second])


def test_the_temporary_iidfile_is_removed(stub_dir: Path) -> None:
    run_script(stub_dir)

    assert not Path((stub_dir / "iidfile.path").read_text()).exists()


def test_the_exit_status_of_the_container_is_the_exit_status_of_the_script(
    stub_dir: Path,
) -> None:
    result = run_script(stub_dir, STUB_RUN_EXIT="7")

    assert result.returncode == 7
    assert not Path((stub_dir / "iidfile.path").read_text()).exists()  # cleaned up on failure too


def test_a_failed_build_never_runs_anything(stub_dir: Path) -> None:
    result = run_script(stub_dir, STUB_BUILD_EXIT="3")

    assert result.returncode == 3
    assert not (stub_dir / "run.args").exists()


def test_the_ci_flag_is_passed_through_by_name_not_value(stub_dir: Path) -> None:
    """`--env TUMBLEWEED_CI` forwards the host's value, and nothing if it is unset."""
    run_script(stub_dir, TUMBLEWEED_CI="1")

    run = recorded(stub_dir, "run")
    assert run[run.index("--env") + 1] == "TUMBLEWEED_CI"
    assert "TUMBLEWEED_CI=1" not in run


SMOKE = "run pytest --no-cov -v -rP tests/smoke tests/sandbox/test_landlock.py"
SLICED = "run pytest --durations=0 --durations-min=0.05 --shard"
PRELUDE = [SMOKE, "run ruff format --check .", "run ruff check .", "run mypy", "run lint-imports"]


def run_linux_checks(
    tmp_path: Path, *, fail_on: str | None = None, bwrap_exit: int = 0, **env: str
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    """scripts/linux-checks with stub `bwrap` and `uv`; returns the result and each `uv` call
    (arguments, then the TUMBLEWEED_CI it saw). The stub `uv` exits 1 on the call whose arguments
    are exactly `fail_on`, so a step whose failure is ignored, or a run after a failure, shows in
    the log."""
    log = tmp_path / "uv.log"
    stubs = {
        "bwrap": f"exit {bwrap_exit}",
        "uv": (
            'printf "%s CI=%s\\n" "$*" "${TUMBLEWEED_CI-unset}" >> "$UV_LOG"\n'
            '[ "$*" != "$UV_FAIL_ON" ] || exit 1'
        ),
    }
    for name, body in stubs.items():
        tool = tmp_path / name
        tool.write_text(f"#!/bin/bash\n{body}\n")
        tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    result = subprocess.run(  # noqa: S603  (argv list, no shell)
        [str(ROOT / "scripts" / "linux-checks")],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "UV_LOG": str(log),
            "UV_FAIL_ON": fail_on or "",
            "TUMBLEWEED_CI": "1",
            **env,
        },
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return result, calls


def test_linux_checks_runs_everything_when_unsharded(tmp_path: Path) -> None:
    """The smoke step is `tests/smoke` and the Landlock tests, not every linux/gtk test, and every
    pytest call gets TUMBLEWEED_CI: the full run executes every linux/gtk test under the guard, so
    a second `-m "linux or gtk"` run only cost ~4 minutes."""
    result, calls = run_linux_checks(tmp_path)

    assert result.returncode == 0, result.stderr
    assert calls == [f"{call} CI=1" for call in [*PRELUDE, "run pytest"]]


@pytest.mark.parametrize("failing", [*PRELUDE, "run pytest"])
def test_linux_checks_stops_at_the_first_failing_step(tmp_path: Path, failing: str) -> None:
    """No `|| true` and no missing `set -e`: after a failing step nothing else runs, and the script
    fails."""
    result, calls = run_linux_checks(tmp_path, fail_on=failing)

    assert result.returncode != 0
    assert calls[-1] == f"{failing} CI=1"
    assert f"{failing} CI=1" not in calls[:-1]


def test_linux_checks_runs_nothing_when_bubblewrap_does_not_work(tmp_path: Path) -> None:
    result, calls = run_linux_checks(tmp_path, bwrap_exit=1)

    assert result.returncode != 0
    assert calls == []


def test_the_first_shard_runs_the_prelude_and_its_slice(tmp_path: Path) -> None:
    result, calls = run_linux_checks(tmp_path, TUMBLEWEED_SHARD="1/3")

    assert result.returncode == 0, result.stderr
    assert calls == [f"{call} CI=1" for call in [*PRELUDE, f"{SLICED} 1/3"]]


@pytest.mark.parametrize("shard", ["2/3", "3/3", "10/12"])
def test_the_other_shards_run_only_their_slice_under_the_guard(tmp_path: Path, shard: str) -> None:
    result, calls = run_linux_checks(tmp_path, TUMBLEWEED_SHARD=shard)

    assert result.returncode == 0, result.stderr
    assert calls == [f"{SLICED} {shard} CI=1"]
    assert "bwrap OK" in result.stdout  # every shard proves bubblewrap works


@pytest.mark.parametrize("shard", ["", "x", "13", "0/3"])
def test_a_malformed_shard_reaches_pytest_and_is_never_a_full_run(
    tmp_path: Path, shard: str
) -> None:
    """pytest refuses it (tests/test_shard.py); the script must pass it on as given, and neither
    fall back to the full suite nor run the prelude on a shard it cannot identify as the first."""
    result, calls = run_linux_checks(tmp_path, fail_on=f"{SLICED} {shard}", TUMBLEWEED_SHARD=shard)

    assert result.returncode != 0
    assert calls == [f"{SLICED} {shard} CI=1"]


def test_linux_checks_uses_no_bash_arrays() -> None:
    """macOS's /bin/bash 3.2 (the one this file's tests find there) treats an empty array as
    unbound under `set -u`, which failed the script on a Mac in CI. Arrays are not needed here, and
    this catches them on any host, which a run on Linux's bash 5 does not."""
    text = "\n".join(
        line
        for line in (ROOT / "scripts" / "linux-checks").read_text().splitlines()
        if not line.lstrip().startswith("#")
    )
    assert not re.search(r"\[[@*]\]|=\(|declare -a|local -a", text)
