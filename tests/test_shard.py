"""The CI shards (tests/plugins/shard.py) are disjoint, complete, and all run by ci.yml (#161).

If a test could fall out of every shard, or a shard of the matrix were dropped, the suite would
shrink without any job failing. These tests are the guard; the pytester tests prove the plugin's
behaviour on a small project, and the real-suite tests prove it on this one.
"""

import importlib.util
import re
import subprocess
import sys
import zlib
from collections import Counter
from pathlib import Path
from types import ModuleType

import pytest

from tests.plugins import host
from tests.plugins.shard import parse_shard, shard_of
from tests.plugins.shard_table import SLICE_COUNT, SLICES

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
    # A path outside the shard table, so that this is the hash and not a table lookup.
    assert [shard_of("tests/zz_not_in_table/test_x.py::t", n) for n in (1, 2, 3, 4, 5)] == [
        1,
        2,
        3,
        4,
        3,
    ]


def test_a_files_tests_stay_in_one_shard() -> None:
    """Only the path counts, never the rest of the node id (a hash of all of it would split a
    file's tests between jobs)."""
    ids = [f"tests/a.py::TestC::test_{n}[p{n}]" for n in range(40)] + ["tests/a.py"]
    assert len({shard_of(nodeid, 8) for nodeid in ids}) == 1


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


def test_the_docker_context_check_runs_once_and_for_real(ci_yml: None) -> None:
    """The step needs a Docker daemon the container lacks, so it runs on the runner, in slice 1
    only (not per slice, never in none), with a missing daemon failing instead of skipping."""
    steps = re.split(r"\n(?=      - )", _ci_job("linux"))
    (step,) = [part for part in steps if "- name: Docker build context" in part]
    assert re.search(r"^        if: matrix\.shard == 1\s*(#.*)?$", step, re.MULTILINE)
    assert re.search(r'^          TUMBLEWEED_REQUIRE_DOCKER: "1"\s*$', step, re.MULTILINE)
    assert "pytest --no-cov tests/test_docker_context.py" in step


def test_a_ci_job_requires_the_workflow_checks_to_run(ci_yml: None) -> None:
    """Without this, every job could skip the checks above and nothing would notice."""
    required = [
        name
        for name in ("macos", "nix")
        if re.search(rf'^\s+{host.REQUIRE_WORKFLOWS_ENV_VAR}: "1"', _ci_job(name), re.MULTILINE)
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


def _generator() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "shard_table_script", ROOT / "scripts/shard_table.py"
    )
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


DURATIONS_LOG = """\
2026-12-06T19:00:00Z ============ slowest durations ============
2026-12-06T19:00:00Z 10.00s call     tests/a/test_big.py::test_one
2026-12-06T19:00:00Z 5.00s setup    tests/a/test_big.py::test_one
2026-12-06T19:00:00Z 9.00s call     tests/b/test_mid.py::test_x[p-1]
2026-12-06T19:00:00Z 8.00s call     tests/c/test_mid2.py::TestC::test_y
2026-12-06T19:00:00Z 1.00s teardown tests/d/test_small.py::test_z
2026-12-06T19:00:00Z 0.10s call     tests/d/test_small.py::test_w
2026-12-06T19:00:00Z (4 durations < 0.05s hidden.)
"""


def test_the_generator_sums_per_file_and_packs_longest_first_around_the_prelude() -> None:
    script = _generator()
    seconds = script.file_seconds([DURATIONS_LOG])
    assert seconds == {
        "tests/a/test_big.py": 15.0,
        "tests/b/test_mid.py": 9.0,
        "tests/c/test_mid2.py": 8.0,
        "tests/d/test_small.py": pytest.approx(1.1),
    }
    # Slice 1 starts 12 s behind: loads 12/0/0, big -> 2 (a tie goes to the lower index), then
    # mid -> 3 (9 < 12 and 15), mid2 -> 3 again (9 < 12), and the small file -> 1 (12 < 15, 17).
    assert script.pack(seconds, 3, 12.0) == {
        "tests/a/test_big.py": 2,
        "tests/b/test_mid.py": 3,
        "tests/c/test_mid2.py": 3,
        "tests/d/test_small.py": 1,
    }


def test_the_generated_table_is_the_module_the_plugin_reads(tmp_path: Path) -> None:
    script = _generator()
    log = tmp_path / "log"
    log.write_text(DURATIONS_LOG)
    output = tmp_path / "shard_table.py"

    assert (
        script.main(["--slices", "3", "--prelude-seconds", "12", "--output", str(output), str(log)])
        == 0
    )

    namespace: dict[str, object] = {}
    exec(compile(output.read_text(), str(output), "exec"), namespace)  # noqa: S102  (our generator's output, in a test)
    assert namespace["SLICE_COUNT"] == 3
    assert namespace["SLICES"] == script.pack(script.file_seconds([DURATIONS_LOG]), 3, 12.0)


def test_the_table_only_names_real_files_and_real_slices() -> None:
    assert SLICE_COUNT == CI_SHARDS
    for path, index in SLICES.items():
        assert (ROOT / path).is_file(), f"{path} is in the shard table but does not exist"
        assert 1 <= index <= SLICE_COUNT


def test_the_table_decides_its_files_and_the_hash_everything_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(SLICES, "tests/a.py", 3)
    assert shard_of("tests/a.py::test", SLICE_COUNT) == 3
    # A table made for N slices says nothing about any other N.
    assert (
        shard_of("tests/a.py::test", SLICE_COUNT + 1)
        == zlib.crc32(b"tests/a.py") % (SLICE_COUNT + 1) + 1
    )
    # A file the table does not know is placed by the hash.
    assert (
        shard_of("tests/new.py::test", SLICE_COUNT) == zlib.crc32(b"tests/new.py") % SLICE_COUNT + 1
    )


def test_the_shard_table_is_not_empty() -> None:
    """An empty table is valid (everything falls back to the hash) but is unbalanced: it means
    nobody ran scripts/shard_table.py on CI's durations (D36)."""
    assert SLICES
