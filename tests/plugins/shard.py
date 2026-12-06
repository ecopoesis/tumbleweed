"""pytest plugin: `--shard I/N` runs one deterministic slice of the suite (#161).

The Linux CI job runs the suite as N parallel jobs, each with its own timeout. A test file belongs
to exactly one shard, chosen by a stable hash of its path (never `hash()`, which is salted per
process), so every job computes the same partition with no shared state and no extra dependency.
Whole files, not single tests: module-scoped fixtures and parametrized families stay together.

The heavy files have their slice in `shard_table.py`, balanced by time from CI's own durations
(`scripts/shard_table.py`); every other file, and any file added since, falls back to the hash, so
the partition is complete whatever the table says.

A malformed spec, or a shard that selects nothing, is an error: a typo must never turn into a green
run that tested nothing. `tests/test_shard.py` proves that the shards of the real suite are
disjoint and together are the whole collection, and that `ci.yml` runs them all.
"""

import re
import zlib

import pytest

from tests.plugins.shard_table import SLICE_COUNT, SLICES

_SPEC = re.compile(r"([1-9][0-9]*)/([1-9][0-9]*)")


def parse_shard(text: str) -> tuple[int, int]:
    """`"2/3"` is shard 2 of 3 (1-based); anything else, including 4/3, is an error."""
    match = _SPEC.fullmatch(text)
    if match is None:
        raise ValueError(f"a shard is I/N with 1 <= I <= N, such as 2/3; got {text!r}")
    index, count = int(match.group(1)), int(match.group(2))
    if index > count:
        raise ValueError(f"a shard is I/N with 1 <= I <= N, such as 2/3; got {text!r}")
    return index, count


def shard_of(nodeid: str, count: int) -> int:
    """The 1-based shard that runs the file of this node id."""
    path = nodeid.partition("::")[0]
    if count == SLICE_COUNT and path in SLICES:
        return SLICES[path]
    return zlib.crc32(path.encode()) % count + 1


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--shard",
        default=None,
        metavar="I/N",
        help="run only the I-th of N deterministic slices of the collected test files",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    spec = config.getoption("--shard")
    if spec is None:
        return
    try:
        index, count = parse_shard(spec)
    except ValueError as exc:
        raise pytest.UsageError(f"--shard: {exc}") from exc
    kept = [item for item in items if shard_of(item.nodeid, count) == index]
    if not kept:
        raise pytest.UsageError(f"--shard {spec} selects no tests: the partition is broken")
    dropped = [item for item in items if shard_of(item.nodeid, count) != index]
    items[:] = kept
    config.hook.pytest_deselected(items=dropped)
