"""The CI shards (tests/plugins/shard.py) are disjoint, complete, and all run by ci.yml (#161).

If a test could fall out of every shard, or a shard of the matrix were dropped, the suite would
shrink without any job failing. These tests are the guard; the pytester tests prove the plugin's
behaviour on a small project, and the real-suite tests prove it on this one.
"""

import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest

from tests.plugins import host
from tests.plugins.shard import parse_shard, shard_of

ROOT = Path(__file__).resolve().parents[1]
CI_YML = ROOT / ".github" / "workflows" / "ci.yml"
# The number of Linux slices in ci.yml; test_ci_runs_every_slice_of_one_matrix makes them agree.
CI_SHARDS = 3


@pytest.mark.parametrize(
    ("text", "expected"), [("1/1", (1, 1)), ("2/3", (2, 3)), ("12/12", (12, 12))]
)
def test_parse_shard_accepts_i_of_n(text: str, expected: tuple[int, int]) -> None:
    assert parse_shard(text) == expected


@pytest.mark.parametrize(
    "text",
    ["", "3", "0/3", "4/3", "1/0", "a/b", "1/3 ", " 1/3", "-1/3", "01/3", "1/03", "1/3/3", "1.5/3"],
)
def test_parse_shard_refuses_everything_else(text: str) -> None:
    with pytest.raises(ValueError, match="I/N"):
        parse_shard(text)


def test_the_partition_is_stable_across_processes_and_versions() -> None:
    """Fixed expectations: the builtin `hash()` is salted per process, so a partition made with it
    would differ between the N jobs, and tests would run twice or never."""
    assert [shard_of("tests/core/test_ids.py::test_x", n) for n in (1, 2, 3)] == [1, 2, 1]
    assert [shard_of("tests/test_scripts.py", n) for n in (1, 2, 3)] == [1, 2, 3]


def test_a_files_tests_stay_in_one_shard() -> None:
    assert shard_of("tests/a.py::test_1[x]", 3) == shard_of("tests/a.py::TestC::test_2", 3)


@pytest.fixture
def small_project(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makeconftest('pytest_plugins = ["tests.plugins.shard"]')
    for name in "abcdefgh":
        pytester.makepyfile(
            **{f"test_{name}": "def test_one():\n    pass\n\ndef test_two():\n    pass\n"}
        )
    return pytester


def _collected(result: pytest.RunResult) -> set[str]:
    return {line for line in result.outlines if "::" in line}


@pytest.mark.parametrize("count", [1, 2, 3])
def test_shards_of_a_project_are_disjoint_and_complete(
    small_project: pytest.Pytester, count: int
) -> None:
    everything = _collected(small_project.runpytest("--collect-only", "-q"))
    assert len(everything) == 16
    parts = [
        _collected(small_project.runpytest("--collect-only", "-q", "--shard", f"{i}/{count}"))
        for i in range(1, count + 1)
    ]
    assert sum(len(part) for part in parts) == len(everything)  # disjoint
    assert set().union(*parts) == everything  # complete


def test_a_shard_runs_only_its_tests_and_reports_the_rest_deselected(
    small_project: pytest.Pytester,
) -> None:
    result = small_project.runpytest("--shard", "1/2")
    outcomes = result.parseoutcomes()
    assert outcomes["passed"] % 2 == 0  # whole files
    assert outcomes["deselected"] == 16 - outcomes["passed"]


@pytest.mark.parametrize("spec", ["", "x", "0/2", "3/2", "1/0"])
def test_a_malformed_shard_is_a_usage_error_not_a_green_run(
    small_project: pytest.Pytester, spec: str
) -> None:
    result = small_project.runpytest("--shard", spec)
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*--shard: a shard is I/N*"])


def test_a_shard_that_selects_nothing_is_a_usage_error(small_project: pytest.Pytester) -> None:
    # One file, many shards: some shard must be empty.
    only = small_project.path / "test_a.py"
    for other in small_project.path.glob("test_[b-h].py"):
        other.unlink()
    assert only.exists()
    results = [small_project.runpytest("--shard", f"{i}/8") for i in range(1, 9)]
    empty = [r for r in results if r.ret == pytest.ExitCode.USAGE_ERROR]
    assert len(empty) == 7
    empty[0].stderr.fnmatch_lines(["*selects no tests*"])


def _ci_job(name: str) -> str:
    text = CI_YML.read_text()
    start = text.index(f"\n  {name}:\n")
    end = re.search(r"\n  [a-z-]+:\n", text[start + 1 :])
    assert end is not None
    return text[start : start + 1 + end.start()]


@pytest.fixture
def ci_yml() -> None:
    """The workflow is in a checkout, not in the Linux image (its context leaves `.github` out), so
    the jobs that test from a checkout (macOS, `nix`) set TUMBLEWEED_REQUIRE_WORKFLOWS=1, which
    makes its absence a failure there; in the container these tests skip, and the check that
    matters there, the partition of the real suite, does not need the file."""
    if CI_YML.exists():
        return
    if host.read_flag(host.REQUIRE_WORKFLOWS_ENV_VAR):
        pytest.fail(f"{host.REQUIRE_WORKFLOWS_ENV_VAR}=1 but {CI_YML} does not exist")
    pytest.skip(f"{CI_YML.name} is not in this checkout (the Linux image has no .github)")


def test_ci_runs_every_slice_of_one_matrix(ci_yml: None) -> None:
    job = _ci_job("linux")
    match = re.search(r"^\s+shard: \[([0-9, ]+)\]\s*$", job, re.MULTILINE)
    assert match is not None, "the Linux job has no `shard: [...]` matrix"
    assert [int(part) for part in match.group(1).split(",")] == list(range(1, CI_SHARDS + 1))
    # N is written once in the workflow: the job total of the matrix, so N and the list agree.
    assert re.search(
        r"TUMBLEWEED_SHARD: \$\{\{ matrix\.shard \}\}/\$\{\{ strategy\.job-total \}\}\s*\n"
        r"\s+run: scripts/test-linux\s*\n",
        job,
    )
    assert re.search(r"^\s+fail-fast: false\s*$", job, re.MULTILINE)
    assert "include:" not in job
    assert "exclude:" not in job


def test_a_ci_job_requires_the_workflow_checks_to_run(ci_yml: None) -> None:
    """Without this, every job could skip the checks above and nothing would notice."""
    required = [
        name
        for name in ("macos", "nix")
        if re.search(rf'{host.REQUIRE_WORKFLOWS_ENV_VAR}: "1"', _ci_job(name))
    ]
    assert required == ["macos", "nix"]


def test_the_real_suite_is_split_into_disjoint_complete_shards() -> None:
    count = CI_SHARDS
    command = [sys.executable, "-m", "pytest", "--collect-only", "-q", "--no-cov"]
    command += ["-p", "no:cacheprovider", "tests"]
    runs = [command, *([*command, "--shard", f"{i}/{count}"] for i in range(1, count + 1))]
    # In parallel: a collection of the whole suite takes about 13 s.
    processes = [
        subprocess.Popen(  # noqa: S603  (argv list, no shell)
            run, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        for run in runs
    ]
    # Per file, not per node id: some parameter ids are random, so they differ between runs.
    outputs: list[Counter[str]] = []
    for process in processes:
        out, err = process.communicate(timeout=240)
        assert process.returncode == 0, err
        outputs.append(
            Counter(line.partition("::")[0] for line in out.splitlines() if "::" in line)
        )
    everything, parts = outputs[0], outputs[1:]
    assert everything.total() > 1000
    assert all(parts), "an empty shard"
    union: Counter[str] = Counter()
    for part in parts:
        assert not set(part) & set(union), f"in two shards: {sorted(set(part) & set(union))}"
        union.update(part)
    assert union == everything, "a test is in no shard, or a shard runs one the full run lacks"
