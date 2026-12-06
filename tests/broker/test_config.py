"""The broker's configuration, and the deny entries it adds to the policy core's (S17)."""

import tempfile
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from tests.broker.rig import scratch_home
from tests.broker.support import World, make_world, resolve
from tumbleweed.broker import DenyRelation, DenyRules
from tumbleweed.broker.config import (
    FS_CALLS_PER_PROMPT,
    GIB,
    MAX_PROMPT_TIMEOUT,
    PROMPT_MARGIN,
    PROMPT_QUEUE_WAIT,
    PROMPT_SLACK,
    PROMPT_WAIT,
    BrokerConfig,
    SnapshotMode,
    SnapshotSettings,
)
from tumbleweed.broker.daemon import ipc_limits
from tumbleweed.broker.deny import DenyMatch
from tumbleweed.core.errors import InvalidValueError
from tumbleweed.ipc.limits import IpcLimits


@pytest.fixture
def home_world() -> Iterator[World]:
    with scratch_home() as root:
        yield make_world(root)


def config_for(world: World, **changes: object) -> BrokerConfig:
    base: dict[str, object] = {
        "data_home": world.base / "data",
        "socket_directory": world.base / "sockets",
        "deny": world.context,
    }
    return BrokerConfig(**(base | changes))  # type: ignore[arg-type]  # the dataclass validates what it is given


def rules_for(world: World, environ: dict[str, str] | None = None) -> DenyRules:
    return DenyRules.build(config_for(world).deny_context(environ or {}))


def check(rules: DenyRules, path: str | Path) -> DenyMatch | None:
    return rules.check(resolve(path))


class TestWhatTheSandboxBuildsItself:
    """The sandbox refuses a grant at or inside these; the broker refuses it at decision time
    (#79), so that a prompt is never shown for something that cannot be run."""

    @pytest.fixture
    def under_tmp(self) -> Iterator[Path]:
        directory = Path(tempfile.mkdtemp(prefix="twcfg-", dir="/tmp"))
        (directory / "inner").mkdir()
        try:
            yield directory
        finally:
            (directory / "inner").rmdir()
            directory.rmdir()

    def test_a_directory_inside_tmp_is_refused(self, home_world: World, under_tmp: Path) -> None:
        match = check(rules_for(home_world), under_tmp)

        assert match is not None
        assert match.relation in {DenyRelation.INSIDE, DenyRelation.EQUAL}

    def test_a_directory_deep_inside_tmp_is_refused(
        self, home_world: World, under_tmp: Path
    ) -> None:
        assert check(rules_for(home_world), under_tmp / "inner") is not None

    def test_tmp_itself_is_refused(self, home_world: World) -> None:
        assert check(rules_for(home_world), "/tmp") is not None

    def test_the_control_without_the_broker_entries_would_have_allowed_it(
        self, home_world: World, under_tmp: Path
    ) -> None:
        # The policy core's own rules do not know the sandbox's /tmp: that is what S17 adds.
        assert check(home_world.rules, under_tmp) is None

    @pytest.mark.parametrize("path", ["/usr/share", "/usr", "/etc"])
    def test_the_runtime_and_system_paths_are_refused(self, home_world: World, path: str) -> None:
        if not Path(path).exists():
            pytest.skip(f"{path} does not exist on this host")

        assert check(rules_for(home_world), path) is not None

    def test_paths_the_sandbox_makes_are_refused_even_if_they_do_not_exist(
        self, home_world: World
    ) -> None:
        rules = rules_for(home_world)

        for path in ("/workspace", "/workspace/x", "/inputs", "/inputs/conn_x/y"):
            assert check(rules, path) is not None, path

    def test_an_ordinary_directory_of_the_user_is_not_refused(self, home_world: World) -> None:
        rules = rules_for(home_world)

        assert check(rules, home_world.home / "Photos") is None
        assert check(rules, home_world.home / "Documents" / "notes.txt") is None


class TestWhatTheBrokerKnows:
    def test_its_own_directories_are_refused_wherever_they_are(self, home_world: World) -> None:
        config = config_for(home_world)
        config.broker_directory.mkdir(parents=True)
        config.workspaces_directory.mkdir(parents=True)
        (home_world.base / "sockets").mkdir()
        rules = DenyRules.build(config.deny_context({}))

        for directory in (
            config.broker_directory,
            config.workspaces_directory,
            home_world.base / "sockets",
        ):
            assert check(rules, directory) is not None, directory
            assert check(rules, directory / "inside") is not None, directory

    def test_the_workspaces_and_the_data_are_not_scanned_for_hidden_links(
        self, home_world: World
    ) -> None:
        """#211: a sandboxed tool's `/workspace` is `<data>/workspaces/<TaskId>`, under the hidden
        namespace of the home: a link it makes there protects nothing."""
        config = config_for(home_world, data_home=home_world.home / ".local" / "share")
        context = config.deny_context({})
        assert context.unscanned == (str(config.workspaces_directory), str(config.broker_directory))
        workspace = config.workspaces_directory / "tsk_1"
        workspace.mkdir(parents=True)
        (home_world.home / "Documents").mkdir(exist_ok=True)
        (workspace / "evil").symlink_to(home_world.home / "Documents")

        rules = DenyRules.build(context)

        assert check(rules, home_world.home / "Documents" / "f") is None

    def test_the_agent_socket_directory_is_refused(self, home_world: World) -> None:
        agent = home_world.base / "agent-dir"
        agent.mkdir()
        environ = {"SSH_AUTH_SOCK": str(agent / "agent.1234")}

        rules = rules_for(home_world, environ)

        assert check(rules, agent) is not None
        assert check(home_world.rules, agent) is None  # nothing but this entry refuses it

    @pytest.mark.parametrize("value", ["", "relative/agent.sock", "/agent.sock", "agent"])
    def test_an_agent_socket_that_names_no_directory_adds_nothing(
        self, home_world: World, value: str
    ) -> None:
        with_it = config_for(home_world).deny_context({"SSH_AUTH_SOCK": value})
        without = config_for(home_world).deny_context({})

        assert with_it.extra == without.extra
        # And the root of the file system, which would refuse everything, is not an entry:
        assert check(DenyRules.build(with_it), home_world.home / "Photos") is None

    def test_the_users_own_extra_entries_are_kept(self, home_world: World) -> None:
        from tumbleweed.broker.deny import DenyContext, ExtraDeny

        mine = ExtraDeny(label="mine", path=str(home_world.base / "mine"))
        context = DenyContext(
            homes=home_world.context.homes,
            config_home=home_world.context.config_home,
            data_home=home_world.context.data_home,
            state_home=home_world.context.state_home,
            cache_home=home_world.context.cache_home,
            extra=(mine,),
        )

        final = config_for(home_world, deny=context).deny_context({})

        assert final.extra[0] == mine
        assert len(final.extra) > 1

    def test_the_context_is_rebuilt_not_edited(self, home_world: World) -> None:
        config = config_for(home_world)

        first = config.deny_context({})
        second = config.deny_context({})

        assert first == second
        assert first is not config.deny
        assert config.deny.extra == ()


class TestTheSettings:
    def test_the_target_requirements_are_the_defaults(self, home_world: World) -> None:
        config = config_for(home_world)

        assert config.require_landlock is True
        assert config.require_scope_limits is True
        assert config.retention == timedelta(days=7)

    def test_a_task_may_cause_five_prompts_in_ten_minutes_and_a_prompt_waits_two_minutes(
        self, home_world: World
    ) -> None:
        config = config_for(home_world)

        assert config.prompts_per_window == 5
        assert config.prompt_window == timedelta(minutes=10)
        assert config.prompt_timeout == timedelta(minutes=2)

    def test_the_transports_waits_outlast_the_longest_prompt(self, home_world: World) -> None:
        """A prompt that waits longer than the caller or the handler would end in a transport
        timeout the caller sees while the broker still asks, and an Allow after it would make a
        grant nobody hears about (#60)."""
        config = config_for(home_world, prompt_timeout=MAX_PROMPT_TIMEOUT)
        spent = config.prompt_timeout + PROMPT_QUEUE_WAIT + FS_CALLS_PER_PROMPT * config.fs_timeout

        assert spent + PROMPT_SLACK <= PROMPT_WAIT  # the caller outwaits everything one takes
        assert ipc_limits(config).handler_timeout >= spent + PROMPT_MARGIN
        assert IpcLimits().request_timeout < PROMPT_WAIT  # (the default is for everything else)

    def test_a_prompt_may_wait_to_be_shown_a_little_longer_than_the_longest_prompt_runs(
        self,
    ) -> None:
        """#145: a prompt queued behind one that ran its full time must not be denied the instant it
        comes up, so the queue wait outlasts the longest user time; and the caller's wait is the
        whole of both plus the margin. Killed by: a queue wait equal to or below the timeout."""
        assert PROMPT_QUEUE_WAIT > MAX_PROMPT_TIMEOUT
        assert PROMPT_WAIT == MAX_PROMPT_TIMEOUT + PROMPT_QUEUE_WAIT + PROMPT_MARGIN

    def test_the_handlers_cover_a_prompt_and_its_file_system_calls_even_with_a_short_grace(
        self, home_world: World
    ) -> None:
        """A grant request (a prompt and its file system calls) is always inside the bound, whatever
        the run grace: the bound is the longest of a request, a write run (its setup and snapshot
        and a prompt, S21) and an undo."""
        config = config_for(home_world, run_grace=timedelta(milliseconds=1))
        asking = (
            config.prompt_timeout
            + PROMPT_QUEUE_WAIT
            + FS_CALLS_PER_PROMPT * config.fs_timeout
            + PROMPT_MARGIN
        )

        assert ipc_limits(config).handler_timeout >= asking

    def test_the_file_system_calls_around_a_prompt_are_inside_the_wait_too(
        self, home_world: World
    ) -> None:
        """A grant request spends `fs_timeout` three times around the prompt: with a long one the
        caller would give up while the broker still asked (and an Allow would be a lost grant)."""
        longest = (
            PROMPT_WAIT - MAX_PROMPT_TIMEOUT - PROMPT_QUEUE_WAIT - PROMPT_SLACK
        ) / FS_CALLS_PER_PROMPT
        ok = config_for(home_world, prompt_timeout=MAX_PROMPT_TIMEOUT, fs_timeout=longest)
        assert ipc_limits(ok).handler_timeout >= PROMPT_WAIT

        with pytest.raises(InvalidValueError):
            config_for(
                home_world,
                prompt_timeout=MAX_PROMPT_TIMEOUT,
                fs_timeout=longest + timedelta(seconds=1),
            )
        with pytest.raises(InvalidValueError):
            config_for(home_world, fs_timeout=timedelta(minutes=5))

    def test_the_directories_are_the_ones_of_the_architecture(self, home_world: World) -> None:
        config = config_for(home_world)

        assert config.broker_directory == home_world.base / "data" / "tumbleweed" / "broker"
        assert config.workspaces_directory == home_world.base / "data" / "tumbleweed" / "workspaces"

    @pytest.mark.parametrize(
        "changes",
        [
            {"require_landlock": 1},
            {"require_scope_limits": "yes"},
            {"retention": timedelta(0)},
            {"retention": 7},
            {"fs_timeout": timedelta(hours=1)},
            {"max_live_tasks": 0},
            {"max_live_tasks": True},
            {"max_concurrent_runs": 1000},
            {"max_runs_per_task": 0},
            {"prompts_per_window": 0},
            {"prompts_per_window": True},
            {"prompts_per_window": 10_001},
            {"prompt_window": timedelta(0)},
            {"prompt_window": timedelta(days=2)},
            {"prompt_timeout": timedelta(hours=2)},
            {"prompt_timeout": timedelta(seconds=121)},  # (the number, not the constant)
            {"owner_prompts_per_window": 0},
            {"sandbox_path": ""},
            {"sandbox_path": "a\0b"},
        ],
    )
    def test_a_setting_outside_its_bounds_is_refused(
        self, home_world: World, changes: dict[str, object]
    ) -> None:
        with pytest.raises(InvalidValueError):
            config_for(home_world, **changes)


class TestSnapshotSettings:
    def test_the_defaults_are_the_plan(self) -> None:
        settings = SnapshotSettings()

        assert settings.mode is SnapshotMode.AUTO
        assert settings.max_bytes == GIB
        assert settings.retention == timedelta(days=7)
        assert settings.max_snapshots == 100

    def test_the_snapshot_places_are_on_the_deny_list(self, home_world: World) -> None:
        snapshots = home_world.base / "vol" / "snaps"
        config = config_for(home_world, snapshots=SnapshotSettings(btrfs_directory=snapshots))

        paths = {entry.path for entry in config.deny_context({}).extra}

        assert str(config.snapshots_directory) in paths
        assert str(snapshots) in paths
        assert str(config.broker_directory) in paths

    def test_a_workspace_budget_is_validated(self, home_world: World) -> None:
        with pytest.raises(InvalidValueError):
            config_for(home_world, workspace_max_bytes=0)
