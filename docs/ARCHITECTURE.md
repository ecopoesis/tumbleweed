# Tumbleweed architecture

Tumbleweed is a Linux-based OS whose primary interface is a prompt (voice first, text
second). There are no installed apps: when the user wants to do something, the system
generates a purpose-built tool from trusted primitives, and saves it for reuse. See
[`handoff.md`](handoff.md) for the original vision and [`DECISIONS.md`](DECISIONS.md) for
the decisions that shaped this document.

This document is the contract that every implementation step and every review is checked
against. If code and this document disagree, one of them is a bug; fix the code or amend
this document in the same PR, with a reason.

## 1. Principles

1. **Model output is data, never code in a trusted process.** Generated UIs are JSON specs
   rendered by a fixed renderer. Generated code runs only inside a sandbox.
2. **The model can ask; only policy or the user can grant.** Privilege decisions are made by
   deterministic code and by explicit user action in trusted UI, never by an LLM.
3. **Least privilege by default.** A sandbox starts with no network, no home directory, no
   IPC sockets, and only its own workspace.
4. **Undo is a feature.** Anything that writes user files is snapshotted first (I13).
5. **Strict types everywhere.** Every boundary is a typed, validated model; every entity ID
   is its own type (see `CLAUDE.md`).

## 2. Process model and trust boundaries

```
 ┌──────────────── tumbleweed-shell (GTK4 app · trusted code · user uid) ─────────────────┐
 │ Chrome (trusted): chat panel, text input, voice indicator, permission prompts,          │
 │                   file picker, grants list, terminal                                    │
 │ Canvas: generated tools, rendered from UI specs by the fixed renderer                   │
 │ Agent runtime: conversation loop, tool dispatch, LLM chokepoint, invocation log         │
 │ Voice: audio capture (key, or wake word + VAD) → STT backend · TTS backend → playback   │
 │ Chat history (SQLite)                                                                    │
 └──────────┬──────────────────────────────────────────────────────────┬──────────────────┘
            │ IPC: Unix socket, framed typed JSON, same-uid peers only │ HTTPS
 ┌──────────▼──────────── tumbleweed-broker (deterministic · no LLM) ─┐   LLM API (Claude;
 │ Policy engine · grant store · tasks & workspaces · tool store ·    │   later via a
 │ sandbox launcher · snapshots · audit log                           │   LiteLLM proxy)
 └──────────┬─────────────────────────────────────────────────────────┘
            │ bubblewrap (seccomp BPF, all namespaces) → tumbleweed-sandbox-exec (Landlock)
     ┌──────▼──────┐  ┌─────────────┐
     │ sandbox run │  │ sandbox run │   one per handler call or run_code
     └─────────────┘  └─────────────┘   no network, sees only /workspace, /inputs, grants
```

| Component | Trust | Owns | Never does |
|---|---|---|---|
| `tumbleweed-shell` | Trusted code handling untrusted data (model output, transcripts, workspace files) | UI, agent runtime, chat history, voice I/O | Executes model output; follows symlinks inside workspaces; shows model text as trusted chrome |
| `tumbleweed-broker` | Trusted, deterministic, the single privilege chokepoint | Grants, policy, tasks, workspaces, tool store, sandbox launches, snapshots, audit log | Imports or calls an LLM; accepts a grant that did not come from policy or a user decision |
| Sandbox | Untrusted | Nothing; it is ephemeral | Reaches the network (unless granted), any host socket (broker, shell, Wayland, X11, D-Bus, PipeWire, host loopback), or files outside its mounts |
| LLM provider | Untrusted output | Nothing | Sees secrets |

In v1 the broker runs as a separate process under the same uid as the shell (systemd user
service on the target; started on demand by the shell in development, with reconnect).
Running the broker and sandboxes under dedicated uids is post-v1 hardening.

### The terminal escape hatch (S05, D18)

A terminal is always one keystroke (F12) or one button (the status strip's "Terminal (F12)") away,
whether or not an API key is configured and whatever state the agent is in: it does not depend on
the responder, the configuration or the broker. It is the **user's** tool in the trusted shell, not
a tool of the agent (I1): there is no code path from the model to it, and the pane has no method
that types into the terminal or reads what it shows. I1 holds because no code of ours does either,
which review and the import contracts check (the agent cannot import the shell at all).
`tests/shell/test_terminal_isolation.py` is a **tripwire** for accidental or casual use, not a
security boundary: a static check of Python cannot stop deliberate obfuscation (`exec` of a computed
string, `ctypes`, a C extension, a monkeypatch from another module), and that is what code review and
the import contracts are for. What it checks:

- In the two modules that use Vte (`shell/terminal_pane.py`, `shell/_vte.py`): every attribute name
  (single-underscore private names apart) is on a list of exactly the names those modules use today;
  the imports are pinned to the exact (module, name) pairs used today, with no `as` rename; only the
  constant signal name `child-exited` may be connected or emitted; no dunder attribute but `__init__`
  and `__name__`; no call of a bare name that is neither defined there, imported from the pinned set,
  nor one of a few builtins; none of `getattr`, `setattr`, `delattr`, `vars`, `eval`, `exec`,
  `compile`, `globals`, `locals`, `__import__`, `attrgetter`, `methodcaller`; no class derived from
  anything of Vte and no `do_*` virtual function; and no key controller (`Gtk.EventControllerKey` or
  `EventControllerLegacy`), also in `window.py`, where `key-pressed`, `key-released` and `event`
  connects are rejected too.
- In the rest of `src/` it is a denylist of names: feeding and pasting (`feed_child*`, `paste_*`),
  reading text (`get_text_range*`, `get_text_selected*`, `get_text_format`,
  `get_text_include_trailing_spaces`, `write_contents_sync`, `copy_clipboard*`, `copy_primary`), the
  pty (`get_pty`, `set_pty`, `Pty.new_sync`, `new_foreign_sync`, `get_fd`, `spawn_sync`,
  `spawn_with_fds_async`), the screen (`match_check*`, `check_match_at`, `check_regex_simple_at`,
  `check_hyperlink_at`, `hyperlink_check_event`, `event_check_*`, `search_find_*`), what the shell says
  (`get_current_*_uri`, `get_window_title`, `get_icon_title`, `get_hyperlink_hover_uri`, any `.props`
  access, and `get_property` or `set_property` of `window-title`, `icon-title`,
  `current-directory-uri`, `current-file-uri`, `hyperlink-hover-uri`, `pty`, and `notify::` of those),
  connecting to the signals `commit` (every keystroke), `contents-changed`, `text-inserted`,
  `text-deleted`, `text-modified`, `text-scrolled`, `selection-changed`, `cursor-moved` and the
  `*-changed` ones for the title and URIs, `emit` or `signal_emit_by_name` of those and of
  `paste-clipboard` and `copy-clipboard`, and subclassing `Vte.*`.

What it does not see: outside the Vte modules, a call through an alias or `getattr`, or a signal or
property named by a variable; a key controller made anywhere but the Vte modules and `window.py`
(there are two, both reviewed and pinned by their own tests: the chat input's Enter key, and
push-to-talk's capture controller on the window, which sees every key including the terminal's and
so does nothing, and returns False, while the focus is in the terminal pane: section 2, "Voice
input", "Speech output" and "Hands-free voice"; hands-free mode adds no key controller);
methods and signals Vte gains later, outside the Vte modules; a terminal widget handed to another
module (it never is); and anything done by obfuscation as above.

- **Embedded**, where Vte 3.91 (the GTK 4 build) is installed (the Linux image, the target): a
  pane under the canvas with a VTE terminal running the user's **login shell**, taken from the
  passwd database (`pwd.getpwuid`), not from `$SHELL`, which is whatever started the shell
  set; `/bin/sh` if the entry is unusable. It starts as `env -i NAME=value ... shell -l` in the
  home directory, because VTE adds this process's whole environment to any it is given. The
  environment is built from nothing: `PATH`, the locale, the session variables (display, bus,
  `XAUTHORITY`, `XDG_*`, `SSH_AUTH_SOCK`) copied when present, `HOME`, `SHELL`, `USER`, `LOGNAME` from
  the passwd entry, and the constants `TERM` and `COLORTERM`; never the API key or any `TUMBLEWEED_*` setting (I6).
  Hiding the pane keeps the shell; its exit closes the pane (a start that fails, or a shell that
  ends within two seconds with a non-zero status, is reported in the pane instead); closing the window
  sends it SIGHUP (SIGKILL after a second), waiting at most two seconds. Whether the shell exits or
  F12 closes the pane, the focus moves to the chat input, and the side panel is shown first if the
  user hid it with F9: the input must be visible to take the focus, and closing the terminal is a
  deliberate return to the chat.
- **External**, where there is no VTE (macOS): `/usr/bin/open -b com.apple.Terminal <home>` there, elsewhere the
  first of a fixed list of known terminals found on the absolute entries of `PATH`, started with no
  arguments, in the home directory, with the same environment and in a session of its own. Nothing
  is read from configuration to choose the program, and every program is started from an argv
  list (`subprocess.Popen`, `shell=False`), so no text is interpolated into a command line. At most
  eight started terminals may be open; closing the window ends those still running as its children
  (not Terminal.app on a Mac, nor terminals that hand the window to a server), signalling every
  group first and waiting at most two seconds in all. On macOS Terminal.app's shell gets the user's
  login environment from LaunchServices, not ours.
- The shortcut is a `Gtk.Shortcut` and the button a widget, **not** GActions: actions are exported
  on the session bus, where any process of the user could ask for a shell to be started. The set
  pinned by `tests/shell/test_session_bus.py` is unchanged.

### Tasks and workspace agents (see D7)

A **task** (`TaskId`) is a unit of work with its own workspace directory, its own grants, and
its own model context for tool results. The agent runtime always operates in exactly one
current task, and every tool call it makes executes with that task's grants and nothing
else. A **workspace agent** is the tuple (task, workspace, grants, the agent loop operating
on them).

- **Lifecycle.** A session starts with a default task that has no grants. `start_task`
  ends the current task and starts a new one; a new session or a shell restart ends the
  current task. Ending a task revokes its `task`/`once` grants. Its workspace is retained
  for 7 days (configurable) and then deleted.
- **Context scoping (S19, D26 (3), (4)).** The agent keeps no taint: it keeps the *context set*,
  the tasks whose turns the model may be sent (reset by `fresh_context=true`, extended by a
  non-fresh start), which follows the chain along which the broker copies taint. Inside a reply a
  task switch replaces earlier tool results with a placeholder. Tool results (file contents, run output, UI event payloads) are tagged
  with their task and are never included in the model context of a later task. Only
  user and assistant text turns carry across tasks, and **none** of an fs-tainted task's
  turns are included in the context of a net-tainted task (I12). A task whose context
  inherits turns from an fs-tainted task starts fs-tainted, unless it was created with
  `start_task(title, fresh_context=true)`, which carries no prior turns.
- **Tool instances.** Each `ToolInstanceId` belongs to the task that created it. When that
  task ends, its instances become inert: `set` handlers and computed state still work
  locally, but `sandbox` and `agent` handlers are disabled until the tool is reopened into
  the current task. (S12 makes the instances and puts up to four on the canvas, `replace` or
  `stack`; S19 gives each the task current when it was shown, and `CanvasTools.task_ended` makes
  them inert: their `agent` sink drops events, their images are refused by the broker, `set`
  handlers, computed state and `patch_state` still work, D26 (5).)
- **Where the sandbox boundary sits.** The agent loop itself runs in the trusted shell
  process because it never executes model output; every *action* it takes is confined
  (grant-checked by the broker; code runs in bubblewrap). This deliberately differs from
  the handoff's "each workspace agent in a bubblewrap container"; D7 records why.

### IPC

Shell and broker share one connection over a Unix socket (D4, implemented in `tumbleweed.ipc`;
the socket directory is in section 9). Either side sends requests and answers the other's,
concurrently, on that one connection.

- **Wire format.** A frame is a 4-byte big-endian length, then that many bytes of UTF-8 JSON, at
  most 1 MiB (`MAX_FRAME_BYTES`, I9). A length over the limit, or zero, ends the connection as
  soon as the header is read, before any of the body. From the first byte of a frame the rest
  has to arrive within 5 s, so a peer that trickles bytes is dropped however slowly it goes.
  Waiting for the next frame to begin is unbounded unless an idle timeout is set, which it is
  not by default: the connection lasts the session and is legitimately quiet. This is the one
  documented exception to "every wait has a timeout" (CLAUDE.md, #59). When set, the timeout
  never fires while a request of either peer is in progress.
- **Messages.** A frame is a pydantic model from one closed discriminated union on `kind`:
  `hello`, `request`, `response`, `error`. The bodies of requests and responses are two more
  closed unions, which each later step extends (`tumbleweed.ipc.messages`). Everything is strict:
  exact JSON types, typed IDs, no unknown fields, no duplicate keys, finite numbers.
  `schemas/ipc.v1.json` is generated from the models, and a test fails when it drifts.
  `ping` and `echo` are in protocol v1 as the transport's own diagnostics: the connection
  answers them itself, so a broker or shell `RequestHandler` never sees them.
- **Handshake.** The client sends `hello` with its protocol version; the server answers with its
  own `hello`, or with an `error` frame (`incompatible_protocol`, `bad_handshake`) and closes.
  Versions must be equal. Before the handshake a server reads one frame of at most 4 KiB within 5 s.
- **Correlation.** A request carries an `IpcRequestId` chosen by its sender, and the answer
  carries the same id. An answer counts only for a request that is waiting on the same
  connection: ids mean nothing on any other. An answer that matches no waiting request is
  ignored (it may have lost a race with a timeout), and a peer that reuses an id still in
  progress ends the connection. Which *prompt* an answer is for is a different matter, and not the
  transport's: the broker keeps each prompt under the connection it sent it to (I5, D25).
- **Directions (#61, D25).** Requests go one way each. `BROKER_SERVES` are what the shell asks the
  broker (including `answer_prompt`, the user's answer, `prompt_displayed`, #145, and
  `cancel_prompts`, D35), `SHELL_SERVES` what the broker asks the shell (`show_prompt`,
  `close_prompt`, and `show_notice`, #167); `ping` and `echo` go both ways. A
  connection made with a `Role` (the broker's server and the shell's client always are) answers a
  request of the other direction with `unsupported_request` before its handler sees it, and `call`
  refuses to send one that no peer of the other role serves. The wire still has one union of
  requests, which is all a frame can say; a handler's exhaustive match is not split by direction
  (what remains of #61).
- **Bounds (I9).** Per connection and direction, 32 requests in flight; a request counts until
  its reply has been written to the transport. Callers wait 30 s for an answer, writing the
  request included; handlers get 25 s to produce one, so that the callee's `timeout` error
  reaches the caller. What waits to be written is bounded:
  - Senders (calls, handler replies) wait while more than twice the frame limit is queued, and
    check again after each wake-up (asyncio wakes them all at once), so they never leave more
    than twice the frame limit plus the frame that crossed it. A request is sent once its frame
    is in the transport: a call that has its answer cannot time out on the queue.
  - The reader answers refusals and diagnostics and never waits for a peer. Those are small, so
    it may queue them up to a further frame limit plus 256 KiB; a peer that lets even that pile
    up is dropped.
  - Who is "not reading" is the stall watch's decision alone: a peer that takes not one byte
    for 10 s while data waits for it is dropped, however the calls that wrote to it ended. It is
    judged at our transport, after the kernel's and the peer's own buffers have filled, so the
    slowest reading that passes depends on the peer's buffering, and the drop comes between 10
    and 20 s after the peer stops. A peer that reads a few bytes per 10 s is not dropped and can
    keep handler slots busy: a deadline for a whole reply is tracked in #60.

  A server keeps at most 16 connections (an `IpcServer` argument; the rest are `IpcLimits`,
  configurable, never above the frame limit). When a connection ends, for any reason, every
  request waiting on it fails at once and running handlers are cancelled. A peer that breaks
  the protocol is sent a last `error` frame and disconnected.
- **Authentication (I2, D4).** Each end reads the other's uid from the kernel, before reading a
  byte from it, and drops the connection unless it is its own: `SO_PEERCRED` on Linux,
  `LOCAL_PEERCRED` (what `getpeereid(3)` wraps) on macOS. If the uid cannot be read the peer is
  refused. The client checks the server too, so it never talks to a socket another user put at
  the broker's path.

### Sandbox launcher

`tumbleweed.sandbox` (S14) runs one argv list, never a shell, in bubblewrap. The broker builds a
`SandboxPolicy` and hands it to a `SandboxRunner`; the package imports none of the broker, agent,
shell, voice or `gi` (section 10).

- **What the program sees.** An empty root, mounted read-only after everything else is in place,
  with: the runtime (`RuntimeSpec`: an allowlist of read-only mounts, `/usr`, the merged-usr
  symlinks and the dynamic loader's two files of `/etc` in the container and CI, a store closure on
  NixOS; nothing from a home directory is accepted); a fresh `/proc` and a minimal read-only `/dev`;
  size-limited tmpfs mounts at `/tmp` and `/dev/shm`; the task workspace read-write at
  `/workspace` (the working directory); retained workspaces read-only at `/inputs/<ConnectionId>`;
  and each grant at its host path. Workspace, inputs and grants are bound by the descriptor the
  broker opened and verified (`--bind-fd`, `--ro-bind-fd`), never by a path bwrap would resolve
  again, so a path swapped for a symlink after the check cannot change what is mounted (the
  mount *sources*; a mount point's parents are another matter, below). bwrap closes the
  descriptors before the program runs. A grant may be, contain or be inside none of `/proc`,
  `/dev`, `/sys`, `/workspace`, `/inputs`, `/tmp`, another grant or a runtime path (a grant inside
  `/tmp` would inherit Landlock's write rule for it; the broker refuses such a request when it is
  made, section 7). No nesting, because bwrap makes the mount point of an inner grant by walking
  the live directory of the outer one, which the program can write to: a symlink planted there
  (`/oldroot`, which bwrap itself uses to reach the host while it builds the sandbox) would send
  that `mkdir` to the host, outside every grant. The broker keeps its grants apart (S17): of two
  grants where one is the other or inside it, only the outer is mounted
  (`tumbleweed.broker.compose.disjoint_mounts`).
- **Flags.** `--unshare-all --unshare-user --disable-userns --die-with-parent --new-session
  --clearenv --cap-drop ALL`, plus a hostname of its own and an explicit `--unshare-net`
  (`--share-net` is nowhere). Without `net.full` the sandbox's `lo` is its own, and no host
  interface, host loopback or host abstract socket is there, and no `/etc/resolv.conf`.
- **The network (S22, D29).** A run whose policy has `network` (the broker sets it when a
  `net.full` grant applies to the run, and then mounts no file grant and no input: `SandboxPolicy`
  refuses the combination, I12) starts bwrap with `--info-fd` and `--block-fd`, and `--uid 0 --gid
  0` (slirp4netns's own sandbox needs `setegid(0)` in the target's user namespace; every
  capability is dropped all the same). `tumbleweed.sandbox.network.NetworkLink` reads the child's
  PID and namespace ids, opens the child's network namespace once and **refuses unless it is the
  one bwrap reported and not the launcher's own** (with `--share-net` bwrap reports none). It
  starts `slirp4netns --configure --disable-host-loopback --enable-sandbox --enable-seccomp
  --ready-fd --exit-fd <pid> tap0` with an empty environment, under `prlimit` (1024 files, 1 GiB
  of address space), joining the user namespace that owns the network namespace (found with
  `NS_GET_USERNS`: `--disable-userns` nests the init in a second one, which has no right over it).
  Only when slirp4netns has said ready does the launcher write `1` to two pipes: bwrap's
  `--block-fd` (which holds the init after setup and before it execs, and also lets go at
  end-of-file) and the helper's `--go-fd`, which does **not**: end-of-file there, whoever closed
  it, is a refusal. So no failure, crash or kill of the launcher starts the program; only a
  written `1` does. 10 s bounds the setup. Any failure raises `SandboxNetworkError` (bwrap's own
  failure, a launch error with its words), closes the gates, kills the held init through a pidfd
  and ends slirp4netns; the broker refuses the run with fixed text and nothing falls back.
  slirp4netns is killed and reaped on every path out of the run, and ends by itself if the broker
  dies (its exit pipe). DNS is slirp4netns's resolver at 10.0.2.3 (port 53 only; it forwards to
  the host's resolver, which may be a loopback stub) and the run's `/etc/resolv.conf` (a memfd,
  read-only, readable by Landlock) says so. The host's loopback is unreachable
  (`--disable-host-loopback`: 10.0.2.2, TCP and UDP) and so are its abstract unix sockets (the
  namespace); everything else the host can reach (its LAN, its own non-loopback services,
  link-local and cloud metadata addresses) is reachable, because that is what `net.full` is (#31
  is the narrower grant, post-v1). There is no certificate store in the sandbox.
- **Environment.** Empty, plus the variables the policy lists, each of which must be on the
  policy's allowlist (otherwise the policy is refused, not trimmed). A name that looks like a
  secret (`key`, `token`, `secret`, `passw`, `credential`, `auth`, `anthropic`) is refused even on
  the allowlist (I6). bwrap adds `PWD`. The environment of a real run is the broker's (S17,
  `tumbleweed.broker.compose`; the launcher only enforces the allowlist it is given): `PATH`,
  `HOME` (`/workspace`), `TMPDIR`, `LANG` and `PYTHONDONTWRITEBYTECODE`, to which a request may add
  only `LANG`, `LC_ALL` and `TZ`. Any other name is refused, not dropped.
- **Limits (I9).** Wall time and output are the launcher's: stdout and stderr are read
  concurrently, each cut at `max_output_bytes`, and exceeding the cap or the wall clock `SIGKILL`s
  bwrap, which takes the sandbox's PID namespace down with it (`--die-with-parent`). CPU time, file
  size, core dumps and open files (256) are `prlimit` rlimits (soft equal to hard, so a CPU
  overrun is an uncatchable `SIGKILL`). `RLIMIT_NPROC` is deliberately not
  used for `pids`: measured in the container (kernel 6.12), bwrap's first fork is counted against
  every process of the uid in the parent namespace, so a limit low enough to stop a fork bomb
  also stops the sandbox from starting wherever the user has that many processes. Memory,
  `pids.max` and a CPU quota come from `systemd-run --user --scope` when the
  host has a systemd user manager whose controllers are delegated. The launcher proves that
  once, by starting a scope and reading the limits the kernel reports for it; a limit it did not
  see applied is not counted. Otherwise memory is `RLIMIT_AS` per process, there is no `pids`
  limit and no CPU quota, and **every result says so** (`LimitsReport.unenforced`, with the reason
  in `detail`). The container and CI have no user manager, so they run the rlimit path; the scope
  path is tested against a stand-in for `systemd-run` there (it cannot show a kernel enforcing the
  limits), and on the target (S27) the scope is expected; its real verification is #73. The probe
  is repeated every 60 s while the plan has no scope, in the background while the old plan stays in
  use so that a probe that hangs stalls no run, and the scope is run by the absolute path
  of the `systemd-run` the probe ran (a bare name is looked up on `PATH`, never in the current
  directory).
- **Seccomp (S15).** bwrap loads a filter built with libseccomp through ctypes
  (`tumbleweed.sandbox.seccomp`; `seccomp_export_bpf` into a memfd, passed with `--seccomp`). It
  allows by default and refuses with `EPERM`: `ptrace` and the other cross-process memory calls,
  the mount family (old and new API), `keyctl`/`add_key`/`request_key`, `bpf`, `perf_event_open`,
  `userfaultfd`, `io_uring_*`, `kexec_*`, the module calls, `unshare`, `setns`, `clone` with any
  `CLONE_NEW*` flag, and some machine operations (`reboot`, `swapon`, clock setting, ...); the
  complete list is `DENIED_SYSCALLS`. `clone3` returns `ENOSYS`: its flags are in a struct behind
  a pointer, which a filter cannot read, and glibc then falls back to `clone`, whose flags it can.
  A system call of any ABI but the native one kills the whole process (i386 and x32 on x86_64,
  32-bit ARM on aarch64; libseccomp's x86_64 programs treat the x32 bit as a foreign ABI), so a
  compat entry point cannot reach a syscall by a number the list does not know. The Landlock calls
  are never denied. A name libseccomp does not know is an error, never a silent gap, and the
  launcher never runs without the filter (`SandboxUnavailable`).
  **Sockets are an allowlist of families.** `socket` and `socketpair` answer `EAFNOSUPPORT` for
  every family but `AF_INET` and `AF_INET6` (both confined by the sandbox's own network
  namespace) and, for `socketpair` only, `AF_UNIX` stream and seqpacket. `AF_VSOCK` would reach
  the host and other guests outside the namespace; `AF_ALG`, `AF_PACKET`, `AF_NETLINK` and the
  rest are kernel attack surface (netlink is only needed to configure interfaces, which a sandbox
  has no right to; glibc's `if_nameindex` uses it, so a program lists interfaces from
  `/proc/net/dev`). `connect` cannot be matched by address family: the `sockaddr` is behind a
  pointer and a filter sees only registers. So the filter refuses what a program needs to have a
  socket to connect to a unix address with: `socket(AF_UNIX, ...)`, and `socketpair(AF_UNIX,
  ...)` of every type but stream and seqpacket (a datagram socket from `socketpair` can be
  `connect`ed to a path afterwards, verified; a connected stream or seqpacket one answers
  `EISCONN`). What this breaks inside a sandbox: servers and clients on unix sockets, so syslog,
  `multiprocessing` managers and D-Bus clients. asyncio's event loop still works (it wakes itself
  through a stream socketpair). **Integer arguments are compared masked to 32 bits**: the kernel
  truncates an `int`, a filter sees the whole register, so `(1 << 32) | AF_UNIX` was `AF_UNIX` to
  the kernel and a different number to a 64-bit compare (the first round's live escape). Every
  equality rule on an `int` uses `MASKED_EQ` with `0xFFFFFFFF`; the range rules (the family limit
  and `personality`) compare the whole register on purpose, because a high bit only makes the
  value larger. A family with any high bit, or at or above the kernel's `AF_MAX`, is refused
  whole. `personality` is allowed only as `PER_LINUX` (0), and `kcmp`, `memfd_secret` and
  `process_madvise` are denied.
  The filter is a deny list, so what it does not name is allowed; that is not an escape because the
  program also has no capabilities, no nested user namespaces, a read-only root and Landlock.
- **The in-sandbox launcher and Landlock (S15).** The first process in the sandbox is
  `tumbleweed-sandbox-exec` (`tumbleweed.sandbox.sandbox_exec`, standard library only). bwrap puts
  its source at `/tumbleweed-sandbox-exec` (`--ro-bind-data`) and runs it with the runtime's own
  interpreter (`RuntimeSpec.interpreter`, `python3 -I -S`), so a runtime needs a Python even when
  the program is not Python. It confirms `no_new_privs` and that the sandbox's seccomp filter is
  loaded (`Seccomp: 2`, and a unix socket cannot be made, also with a high bit on the family,
  which only that filter stops) and refuses otherwise. It runs with **no environment of the
  policy's** (`--clearenv`, no `--setenv`): the program's variables arrive as `--env NAME VALUE`
  arguments and are applied only to the program, so a `LD_PRELOAD` cannot run code in the
  launcher before Landlock (the policy refuses `LD_*`, `GCONV_PATH`, `LOCPATH`, `NLSPATH`,
  `MALLOC_*`, `GLIBC_TUNABLES`, `HOSTALIASES` and `RES_OPTIONS` as well, as defence in depth;
  `PYTHON*` is the program's business and the launcher runs `python3 -I`). It reads the
  environment bwrap built from `/proc/self/environ` (Python adds `LC_CTYPE` to its own), applies a
  Landlock ruleset, writes a report on a pipe that the `exec` closes (the program never holds it),
  and `exec`s the program.
  The ruleset is derived from the policy's mounts (`landlock_rules`), so the two cannot drift:
  the runtime, inputs and read grants allow read and execute; the workspace, write grants, `/tmp`
  and `/dev/shm` are writable (but no sockets or device nodes can be created in them); `/dev`
  allows reading and writing its device files; `/proc` is read-only. Nothing else is allowed, `/`
  and `/etc` cannot even be listed, and a path that is mounted but not in the ruleset is blocked
  (`tests/sandbox/test_landlock.py`). Rights are those of the kernel's ABI as detected
  (`landlock_create_ruleset` with the version flag): ABI 1 rights always, `REFER` from ABI 2,
  `TRUNCATE` from ABI 3, and from ABI 6 (Linux 6.12) the scope that stops connecting to abstract
  unix sockets made outside the sandbox. Not covered, and not claimed: ioctls on device files,
  signals, the network (a sandbox has none), pathname unix sockets (Landlock's scope covers
  abstract ones; seccomp is what keeps a program from making a socket at all, and the namespaces
  keep host abstract sockets out), and, on kernels before ABI 2 and 3, renames across
  directories and truncation. Executing is allowed wherever reading is, as the mounts allow it.
- **`require_landlock`.** A policy field, true unless set otherwise, which is what the target
  needs. With it true, a kernel that has no usable Landlock (`ENOSYS`, `EOPNOTSUPP`, or `EPERM`,
  which is an outer seccomp filter refusing the call; any other answer is a refusal, not "no
  Landlock") makes the run raise `SandboxUnavailable` before the program starts, and so does a
  report that does not say Landlock was applied (the runner checks it, it does not trust it), so a
  weaker sandbox is never what runs by accident. A dev kernel without it (Docker Desktop's, #44)
  sets it false, and then every
  result says so: `SandboxResult.hardening.landlock` is `unavailable`, with the kernel's answer in
  `detail`. Where Landlock is there it is always applied, whatever the flag says. Any other failure
  of the launcher (a missing mount path, `no_new_privs` unset, a filter not loaded) refuses too.
  The broker decides where it may be false (S17, D17): only by the daemon's own setting
  (`tumbleweed-broker --no-landlock`, for a development host), never by anything a request says;
  the setting is on by default and is written to the audit log when the daemon starts.
- **Failure.** A program that fails is a result. A sandbox that could not be set up (a mount
  source gone, a program that does not exist, user namespaces refused, a scope that cannot be
  started, a launcher that refused) raises `SandboxLaunchError` with the message of whoever
  refused (bwrap, or the launcher's own) and runs nothing: there is no fallback to an unconfined
  run. bwrap reports the program's exit status only once it has run it, which is how a setup that
  failed is told from a program that did; the launcher's report is how a launcher that refused or
  could not `exec` is told from a program that failed.
- **Known gaps.** Memory is per process without a scope, so a program that starts many processes
  multiplies it; `memfd` and SysV shared memory are not address space of the process and escape
  `RLIMIT_AS` (the scope's memory limit covers them; without one, the open-file limit and the wall
  clock are what bound them); a fork bomb is bounded only by the wall clock (and the memory its
  processes use) without a scope; and nothing bounds the disk a program writes to its workspace
  beyond the per-file limit. The broker refuses, unless told otherwise
  (`--allow-unenforced-limits`, for a development host), a run on a host whose runner reports the
  pids or memory-total limit as unenforced (S17); these and the other gaps are tracked in #74.

- **Running code (S20, D27).** The runtime's Python is the system one, found as `python3` on the
  sandbox's own `PATH` and run as `-I` (in the Linux image Pillow and numpy come from Ubuntu's
  packages under `/usr`). Code and inputs are not arguments, which another user of the host could
  read in its process list: they are the run's **payload**, bytes the broker (`RunInSandbox.payload`,
  `SandboxPolicy.payload`) puts in the sandbox as the read-only file `/tw-payload`, which bwrap makes
  from a memfd (`--ro-bind-data`, as it does the launcher). The path is a reserved target, and
  Landlock allows reading that one file. For a handler the command is the shim
  (`tumbleweed.sandbox.handler_shim`, standard library only, passed as `-c`) on that file, which
  holds one JSON document of the declared inputs and the tool's modules; for `run_code` the command
  runs the payload, the source, as a script. The shim imports a module by
  `spec_from_file_location` under a private package whose path is a directory it just made, so no
  module name can resolve to the standard library (#56). The shell and the broker never compile,
  import or evaluate that text. A handler's result is one JSON line that the trusted side parses
  again with a closed model and applies only to the declared outputs
  (`UiRuntime.apply_sandbox_result`). `tumbleweed.sandbox.handler_protocol` builds the command and
  payload and reads the line (the broker builds a stored tool's run from it, S24, D30 (3)); `agent.handler_runs`
  decides when runs start (debounce, one in flight per instance) and `agent.code` starts them.

### Broker daemon

`tumbleweed-broker` (`tumbleweed.broker.daemon`, S17, D17) serves the broker over the IPC of this
section. It is built in layers that the import contracts keep apart: the policy core of section 7
and the storage (`audit`, `store`, `workspaces`, `privatefs`) know nothing of the transport;
`service` is what each request does, `daemon` is the server and `client` is the shell's side
(`BrokerClient`, typed calls), and only those three, and `toolscli` (the `tumbleweed-tools` command,
a client of the broker), import `tumbleweed.ipc`, which imports nothing of the broker. Nothing in
the broker imports the agent or an LLM (I2).

- **Requests and answers.** `start_task`, `end_task`, `request_grant`, `revoke_grant`,
  `read_workspace_file`, `list_workspace`, `read_file`, `list_dir` and `run_in_sandbox`
  (`tumbleweed.ipc.broker_messages`), the undo requests `undo_last_change` (the model's, of its own
  task), `undo_snapshot` and `list_snapshots` (the user's, from the chrome's undo list: no model
  tool sends them, and like the tool store's they are served to any connection of the user), and
  the tool store's `list_tools`, `show_tool`, `export_tool` and `import_tool` (`tumbleweed.ipc.tool_messages`, section 5). Every body is a strict model with
  bounded fields before the service sees it, so a request the schema refuses ends the connection
  like any malformed frame. A request the broker declines is *answered* with `Refused`: a closed
  reason (`unknown_task`, `invalid_request`, `denied`, `not_granted`, `not_found`, `unsafe`,
  `too_large`, `busy`, `exhausted`, `unavailable`, `timeout`, `failed`, `conflict`, `no_undo`,
  `workspace_full`, `not_undoable`, `unknown_prompt`) and fixed text that never
  repeats a path, a command, a name from a tool or the model's reason. A denied grant is an ordinary answer (`GrantOutcome(granted=false)`).
- **Tasks.** `start_task(previous, fresh_context)` ends `previous` and makes the new task, with a
  private workspace (`<workspaces>/<TaskId>`, mode 0700), copying `previous`'s taint unless
  `fresh_context`: the broker owns taint and the caller only says whether the model's context
  carries over (I12). A task belongs to the connection that made it: any other connection is
  answered `unknown_task`. When a connection ends its tasks end, and a broker that starts ends
  whatever a stopped one left live (their once and task grants are revoked, their workspaces are
  kept and their taint stays on record). At most 16 tasks are live, counted (with the ones being
  made) before the workspace is, so tasks started together cannot all pass the cap. The taint a
  new task inherits is read where the new task is recorded, after the workspace exists, with no
  `await` in between: a grant or read on the task it replaces that completed while the workspace
  was being made is inherited, as is the taint of one that ended meanwhile (I12).
- **Grants and prompts.** `request_grant` canonicalises the path once, decides with
  `policy.decide`, and only when no grant covers it and policy allows one asks a
  `PromptInterface`: `ShellPrompts` (S18), which asks the shell that made the task over its
  connection, or `AutoDeny` for a broker with nobody to ask, so nothing can be granted without a
  user. A prompt gets the structured capability (or, for a request for the picker, `fs.pick` and
  no path), the scopes it may offer (`once`, `task`, and `tool` for a user-triggered run of a tool opened
  from the store, S24) and the
  model's reason as text to be quoted. Its answer is checked against what was offered; a timeout
  (a wait to be shown, then the user's time: below), an exception, a scope not offered, an answer that is not one of the two kinds and a
  picker answered without a choice (or any other prompt answered with one) are all a denial. The
  grant is issued by `policy.issue_grant` after the
  deny rules are rebuilt, against the path as it was resolved *before* the prompt, so what the user
  saw is what is recorded. Beyond S16's rules the broker refuses, at decision time and without
  asking, what the sandbox would refuse to mount (section 7). A once grant that has been used up is
  dropped at that moment (and marked revoked in the database), so the grants a task holds, at most
  64, are the ones that can still be used; an audit entry that lists grant IDs holds the first 64
  and says how many there were, so that no task is too big to end.
- **Files.** `read_file` and `list_dir` take an absolute path and a `RunId`; they never prompt. The
  decision (`decide`), the consumption of a once grant, the task's taint and the audit entry are
  one transaction, written before anything is opened; then the grant is opened with
  `open_granted` and the part below it with `open_below(expect=<what the decision saw>)`, so a
  swap after the decision refuses instead of redirecting (I11). A read is at most 512 KiB and
  refused, not cut, beyond the limit; a listing has at most 1000 entries, reports a symlink as a
  symlink and leaves out names with control or format characters (and says how many). The same
  without a decision, for the task's own workspace, with `read_workspace_file` and
  `list_workspace`; those are not audited (they are not decisions). A read or listing that the
  decision allowed (and recorded as `allowed`) but that opening refused (a swapped file, a
  vanished one, a hung mount) gets a second `file_access` entry, `refused`, with the reason.
- **Runs.** `run_in_sandbox(task, run, command, env, wall/cpu seconds, output limit)` is composed
  from the task's grants as `select_grants` selects them for that run: every applicable `fs.read`
  and `fs.write` grant is opened by `open_granted` (any failure, a swapped or vanished path,
  refuses the whole run), kept disjoint (`compose.disjoint_mounts`, D28: a read inside a write is
  merged into it, a write inside a read refuses the run, and at most 16 places may be written), and
  bound at its host path by descriptor, read-only or, for a write grant, read-write, with the task's
  workspace read-write at `/workspace`. A run that mounts a write grant starts only after the
  snapshot of those places is recorded, in the transaction that authorises it, or after the user
  accepted "no undo" for that run (I13, section 7); it is refused while the task's workspace holds
  more than its budget, and while an undo of the same places is in progress. A `net.full`
  grant gives the run a network (S22, below) and then no file grant. The once grants the run uses are consumed, the
  task's taint raised and a `sandbox_run` audit entry written in one transaction *before* the
  program starts; `sandbox_run_result` follows when it ends. A `RunId` can be used once, and
  it and the run's place under the task's cap are reserved before the first `await`, so requests
  that arrive together cannot all pass; at most 4 runs are in progress (a fifth is refused, not
  queued) and 1000 per task. Every refusal once the task is known (a forbidden variable, a reused
  ID, a cap, a granted path that was swapped, grants that changed while the run was set up, a
  timeout, the host's limits; except when the audit log or the database itself fails) is recorded
  as a `sandbox_run` entry with outcome `refused` and a reason; a run cancelled before it was
  authorised is recorded the same way. The limits a request may set are bounded (at most 120 s of
  wall clock, 256 KiB of output per stream) and the rest are the broker's. **The host must be able
  to enforce what I3 requires:** unless the daemon was told otherwise (`--allow-unenforced-limits`)
  a run is refused, before anything is opened, when the runner reports the `pids` or total-memory
  limit as unenforced; and Landlock is required unless `--no-landlock` (above). Both settings are
  the daemon's and are written to the audit log at start. Ending a task, or its connection ending,
  cancels its runs: the sandbox is killed and the run's result entry says `cancelled`.
- **The audit log (I7).** `<broker>/audit.jsonl`: append-only JSONL, one typed entry
  (`tumbleweed.broker.audit`, a pydantic model with a `kind` and a format version `v`) per daemon
  start, task start and end, grant decision (covered, granted, denied, with the model's reason
  quoted and cut; a grant the user allowed but the broker then refused, because the task ended,
  the grant cap was reached or the file system hung, is a denied entry with that reason, and the
  cap is checked before the user is asked), read or listing under a grant (allowed, refused, or
  allowed and then refused at the open), revocation, run (authorised or refused, then its
  result), workspace deletion, and the tool store's changes and hand-outs (`tool_saved`, for a
  saved or an imported version; `tool_exported`; `tool_import_refused`, with a closed reason and
  nothing of the bundle: section 5). It is opened `O_APPEND |
  O_NOFOLLOW` as a regular file of ours, mode 0600, in a 0700 directory; an entry goes out in one
  write and a failed one is cut back, so the file never holds half a line. The whole file is
  ASCII (non-ASCII text is `\u` escaped), so that no character a reader might take for a line
  break (U+0085, U+2028, U+2029 included) can start a second entry. An entry is written before
  the act it records, inside the act's database transaction; if it cannot be written the act does
  not happen and the request is answered `unavailable`. If the commit itself fails after the
  entries were written, a `rolled_back` entry follows them, naming their kinds: the log never
  keeps saying that something happened which did not. It is not fsynced (it survives a
  crash of the broker, not a loss of power), not tamper evident and not rotated: anything running
  as the user can edit it, which section 8 puts out of scope, and rotation is a follow-up (#82).
  Later steps add fields with defaults or kinds of entry; only the tool store's entries name
  content, by the hash of a package.
- **The store.** `<broker>/broker.sqlite3` holds tasks (taint, when they ended, the identity of
  their workspace) and grants (their JSON, validated strictly when read back; a record that
  cannot be read grants nothing and is skipped). It is accepted only after one read snapshot shows
  it is exactly ours (`application_id`, `user_version` and every row of `sqlite_master`, the
  automatic indexes included, compared with what the migrations produce); anything else, a newer
  version too, is refused with the file untouched, not even switched to WAL. Directory and file
  are opened through descriptors with `O_NOFOLLOW`; `FsIdentity` is kept as text because SQLite's
  integers are signed. From schema version 2 the file also holds the tool store's index (section 5),
  FTS5 search table and its shadow tables included in that exact comparison, which is why the tool
  store shares this file: one hardened open, one signature, and one transaction with the audit entry
  of each change.
- **Workspaces and retention.** A workspace is opened by the identity recorded when it was made
  (`StoredPath.open`), never by name. Seven days after its task ended (`BrokerConfig.retention`,
  checked in the background as soon as the broker has started, and every hour) it is deleted
  through descriptors only: nothing a symlink in it
  points at is touched, a directory the program made unreadable is given a mode first, and a tree
  nested deeper than 128 levels is left in place and reported as failed. A workspace that cannot
  be deleted is tried again after a pause that doubles with every failure (an hour, up to a day;
  the count and the time are in the database), so that a few undeletable ones do not hold up the
  rest of the queue. A directory in the workspaces directory named like a task that the database
  does not know (a crash between making it and recording it) is removed in the same first sweep;
  one whose task is being made is not an orphan, and any other name is left alone. A workspace
  whose creation was abandoned (the request was cancelled or timed out) is removed when the
  creation finally returns.
- **The file system can hang.** Every decision-time and run-time open, walk, read and deletion
  runs on a pool of four threads of its own (`FsWorker`) with a deadline (5 s; 60 s to delete); on
  timeout the request is answered `timeout`, whatever the abandoned call finally returns is
  discarded and a descriptor it opened is closed. If every thread is stuck the requests that need
  the file system time out and the others are still answered.
- **Connections (#59, #60, #61).** The daemon serves at most 8 connections. A request may take as
  long as the longest run plus its setup (`handler_timeout` 170 s). A connection that receives
  nothing for 90 s while nothing is in progress is closed, and `BrokerClient` pings every 30 s,
  so a quiet shell is not idle and a dead one does not keep its slot. The caller's deadline does
  not travel with a request and a caller that gives up cannot cancel it (#60: a run ends at its
  own limit, and the connection ending cancels it); the prompt does not need it (below).
  Requests go one way each (see Directions). `BrokerClient` gives the typed request-to-response
  pairing at the API a caller uses.
- **The trusted prompt (S18, D25).** A prompt is two requests, so that no handler waits for a
  person. The broker sends `show_prompt` (a fresh `PromptId`, the task and tool, the access as the
  broker resolved it, the scopes, the model's reason, `expires_in_ms`, the user's time once it is shown, and
  `queue_ms`, how long it may wait to be shown) to the connection that
  made the task; the shell acknowledges at once, or refuses `busy` when its queue is full, which is
  a denial. The user's answer comes back as `answer_prompt(prompt, allow(scope, picked) | deny)`.
  The broker keeps each prompt under the connection it sent it to and takes an answer only from that
  one, once: another connection's answer, a replay, an unknown or an answered or closed id is
  `Refused(unknown_prompt)`, and the other connection's attempt leaves the prompt as it was. When
  the broker's timeout ends the wait it sends `close_prompt`, and so it does when a `show_prompt`
  failed after the shell may have taken it; when the shell's connection ends, whatever waits for it
  is denied at once. **A prompt that waited behind another has its own full time (#145, D25):** the
  shell sends `prompt_displayed(prompt)` when the prompt first comes up, and the broker then waits
  `prompt_timeout` from the moment *it* receives that. Until then it waits at most
  `PROMPT_QUEUE_WAIT` (125 s) and denies a prompt never shown as `prompt_not_shown`. Only the
  connection a prompt was sent to may say it, once; anything else is `Refused(unknown_prompt)`. So
  one prompt waits at most `prompt_timeout + PROMPT_QUEUE_WAIT` (245 s) from the send, whatever the
  shell says or does not say. **A reply that ends takes its prompts with it (D35, #189):** when a reply is
  cancelled, times out or fails, the agent sends `cancel_prompts(task, run)`; the broker answers the
  waiting request `Denied(request_cancelled)` (audited as that, not as the user's `user_denied`; a
  prompt of a run already cancelled is `Denied(cancelled_unshown)`; every reason is a `DenialReason`),
  sends `close_prompt`, and refuses a late `answer_prompt` as `unknown_prompt`, so no grant is
  issued for a reply that is gone. Only the connection that owns the task can cancel its prompts. A
  task that ends (new session, `start_task`, `end_task`) takes all its waiting prompts down the same
  way. **At most 5 prompts per task in 10 minutes** (`prompts_per_window`,
  `prompt_window`; a picker counts): the rest are denied without asking, with fixed text for the
  model, and audited (`rate_limited`). The allowance is the lineage's: a task started with
  `previous` has what is left of its predecessor's (`fresh_context` or not), whether the predecessor
  is live or ended within the window (the allowances of ended tasks are kept for `prompt_window`, at
  most 256 per connection, the oldest evicted first: a lineage whose allowance was evicted gets a
  fresh per-task one, still under its connection's ceiling), so that a model that starts tasks gets
  no more. One connection also has a ceiling over all its tasks (15 in the window,
  `owner_prompts_per_window`; the denial says it was the connection's: `rate_limited_connection`),
  so that tasks started from nothing do not multiply it; it and the kept allowances go when the
  connection closes, so a reconnect starts over (#147). The window runs on a monotonic clock, so a
  wall clock that is set neither holds nor frees a task. One connection holds at most 8 prompts at
  once (the shell's queue), whatever the rest ask; a prompt that is denied for being busy, failed or
  timed out says so to the model, and only a user's Deny is "the user did not allow it". The wait is
  `prompt_timeout`, at most 120 s (`config.MAX_PROMPT_TIMEOUT`), counted from when the prompt is
  shown, after at most `PROMPT_QUEUE_WAIT` (125 s) behind other prompts. A request spends it and up to three
  file system calls (`FS_CALLS_PER_PROMPT`, each bounded by `fs_timeout`): `BrokerConfig` refuses
  settings where those, `PROMPT_QUEUE_WAIT` (125 s) and 5 s are more than `PROMPT_WAIT` (275 s), which is what
  `BrokerClient.request_grant` waits, and the daemon's handlers get at least that and a margin. So a
  transport timeout can never come before the broker has stopped asking (an Allow after one would
  make a grant the caller never hears about, #60). The prompt's `tool` (and its name from the index) is set when the request
  carries a verified binding to a stored tool (S24, D30 (2)), and null otherwise. A request may ask for the **picker** (`fs.pick`, file or folder): the shell opens a
  `Gtk.FileDialog` when the user presses "Choose", and the path the user picks (received text, so
  not a decision already made) is resolved and issued like any other: deny rules, taint rule and
  grant cap apply, the grant records `origin = picker`, and the audit entry has the picked path (a
  net-tainted task is refused before the user is asked). Nothing here knows about GTK or voice.
- **Development.** `BrokerConnector` connects and, if nobody is there, starts `python -I -m
  tumbleweed.broker.daemon` detached, from `/`, with a minimal environment of its own (never the
  shell's: the API key is not passed on, I6; `-I` and the working directory keep a module planted
  where the shell runs from out of the broker) and retries with backoff for at most 30 s; on the
  target a systemd user service starts the daemon (S27). The shell wires it in S19 (#89, D26 (8)): `agent.broker_link.BrokerLink` owns the one
  `BrokerClient` on a loop and thread of its own, connects on first use and reconnects with a
  growing pause. `BrokerClient`'s heartbeat stops only when the connection ends; a ping
  that times out or is refused is logged and the next is tried.

### Voice input (S06, D20)

`tumbleweed.voice` turns a held key (or a toggled button) into a user message. The user holds
Ctrl+Space, or clicks the Mic, and `VoiceInput` (GTK-free: `press`, `release`, `cancel`, observers)
runs `IDLE -> LISTENING -> TRANSCRIBING -> IDLE`; the voice indicator shows the phase. The main thread
never waits on audio or on the network: an *audio worker* thread opens, stops and cancels the capture
(`AudioSource`, in production `GStreamerAudioSource`: a pipeline of fixed element names that ends in
16 kHz mono PCM; `osxaudiosrc` on macOS, PipeWire or Pulse on Linux) and a *speech worker* thread
makes the HTTP request (`SttBackend`, in production `WhisperServerBackend`, whisper.cpp's
`whisper-server`, reached at a configurable URL so that a VM can use its host's Metal). Both are daemon
threads; results come back through the injected main-thread dispatcher, tagged with the utterance's
generation, so what an abandoned utterance finds later is dropped.

- *Trust.* The microphone is open only while the user holds the key or has toggled the button.
  The transcript is untrusted text from a server (and, behind it, from whatever the microphone
  heard: "Ambient audio", section 8). It is made safe in one place, `stt.clean_transcript`: exactly
  a `str`, at most the transcript's 16 KiB for a user message, strictly encodable, controls and
  format characters (right-to-left overrides, zero-width spaces) removed, whitespace collapsed, and
  nothing at all if it is only `[BLANK_AUDIO]` or the like. It enters the input as the **user's own
  words** (it is not framed as untrusted data to the model, because it is what the user said, as
  typing would be, and carries no more authority); it is shown with plain-text APIs (I4). With
  `edit_before_send` it waits in the input to be edited, and a draft that is already there is never
  sent by a transcript. It cannot approve anything: prompts and pickers take keyboard and pointer
  input only (I10), and the key and button are plain widgets, never `GAction`s, which would be
  exported on the session bus.
- *Bounds (I9).* A recording stops by itself at `max_utterance_seconds` (default 30, at most 120): the
  cap is in bytes, in the buffer that takes the samples (`BoundedPcm`), so a device that keeps
  delivering cannot grow memory. A tap shorter than 300 ms is not sent. `request_timeout` (default
  30 s, at most 120) bounds the **whole exchange**: every operation of the request (name lookup,
  connecting, the TLS handshake, each write, each read) runs through `voice.budget.BudgetBackend`,
  which cuts it to what is left of one deadline and fails once there is none, so a server that
  answers a byte at a time, or reads the upload slowly, is cut off at the deadline. The one thing it
  cannot shorten is the operating system's resolver once asked (the request stops waiting for it; the
  lookup's own thread ends with it; an IP address needs none). The user can abandon a request
  (`AbortSignal`, set by `VoiceInput.cancel`: Esc, closing the shell), which shuts its sockets down at
  once, so the next utterance does not queue behind it. It reads at most
  `max_response_bytes` (default 64 KiB, at most 1 MiB) counted as the bytes arrive, before decoding,
  and refuses a response with any content encoding, any status but 200, any type but JSON. Redirects
  are not followed and the environment's proxies are ignored. `Accept-Encoding: identity` is asked for.
- *The URL* (`voice.endpoint.SttEndpoint`) is validated wherever one is made: http or https, a host
  that is a DNS name or an IP address, no credentials, query or fragment, a conservative path; only
  `scheme://host:port` is ever logged or shown. Plain `http` to a host that is not the loopback is
  allowed (a VM reaches its host over a private network), logged as a warning, and then a transcript
  is **never sent automatically**: `edit_before_send` is forced on (`voice.factory`), because anyone on
  the network could rewrite what comes back.
- *Audio is never persisted.* It exists in memory from the capture callback to the request body. No
  voice module can write a file (an AST scan), the pipeline is built from fixed elements none of
  which writes (checked by name), and an utterance run under a Python audit hook writes nothing
  (`tests/voice/test_no_audio_on_disk.py`; an audit hook cannot see native writes, so a Linux test
  also runs a real GStreamer capture and checks that no file appears).
- *Keys.* Push-to-talk is a capture-phase key controller on the window, the one place the
  terminal's lint cannot see (S05's "key controller made elsewhere" gap), so it is reviewed and pinned
  (`tests/shell/test_terminal_isolation.py`: it connects only `key-pressed` and `key-released`, reads
  only the key value and the modifiers, and has no other name in its handlers). While the focus is
  in the terminal pane it returns False at once and keeps no state: Ctrl+Space is the shell's
  (set-mark), and no keystroke typed there is looked at beyond its key value. Elsewhere the key is
  *latched*: the first press starts a recording, repeat is consumed and ignored (a held or stuck key
  cannot record again when its utterance ends), the release of Space or Ctrl ends what the keyboard
  started (not a recording the Mic button started), and so does the window losing focus. The one
  other key it takes is a plain Esc **while an utterance is in progress**, which abandons it even
  with the terminal focused (the terminal gets the bubble-phase Esc first); with nothing in progress
  Esc is untouched, so vim still gets it. (Since S07 it also takes Esc while a reply is being spoken,
  but never while the terminal has the focus: "Speech output" below.) The Mic button takes no focus (like the Terminal button),
  so an utterance never leaves the window without a focused widget.
- *Configuration.* `[voice]` is read apart from `[agent]` (`agent.config.load_voice_config`): a
  mistake in it turns voice off, with a logged message, and leaves the agent working, and the other
  way round; a syntax error in the file is both's.
- *Failures* are fixed text shown next to the Mic button (never a server's or a library's words),
  and the shell keeps running; a bug in a backend is logged by type and place, not by message.

### Speech output (S07, D22)

`tumbleweed.voice` also reads the assistant's reply aloud as it streams. `SpeechFeed` (shell) observes
the `Transcript` and calls `SpeechOutput` (GTK-free: `begin_reply`, `feed`, `end_reply`, `stop`,
`set_muted`, observers); a streaming assistant message begins a reply, each growth of its text is fed
as new text, and completion ends it. `SentenceChunker` makes the text speakable and cuts it into
sentences; a *synthesis* worker runs the `TtsBackend` (production: `PiperBackend`) and a *playback*
worker the `AudioPlayer` (production: `GStreamerAudioPlayer`), in order, so the first sentence is
audible while tokens still arrive. Both are daemon threads, main-thread calls never wait on them, and
results come back through the injected dispatcher tagged with the reply's generation.

- *Trust.* The text is model output. It is made safe in one place, `voice.speakable`: fenced code
  dropped, Markdown marks and addresses removed, controls to spaces, format characters (bidi
  overrides, zero-width spaces), lone surrogates and unassigned code points dropped, one line of at
  most `max_sentence_chars` (default 400, at most 1000), a reply of at most `max_reply_chars` (default
  4000, at most 20000; the user is told once if it is cut). It is spoken, never executed or shown
  through this path, and speaking it approves nothing (I10).
- *Piper.* One process per sentence: argv `[piper, --model, <voice>, --output_raw]` (no shell) from
  two configured absolute paths, never from model output: the program is resolved and must be an
  executable regular file, the voice model must be a regular file at an already canonical path (no
  symlink, no dots), checked at start-up and again before every process. The sentence is on **stdin**,
  never on the command line. The environment is `PATH`, `LANG`, `LC_ALL` and nothing else (I6: the API
  key and the broker's and shell's variables never reach it; tested). The child has no inherited
  descriptors, its own session and process group, and `/` as its directory. *Bounds (I9):* audio is
  capped in bytes as it arrives (`max_audio_seconds`, default 60, at most 300), error output is
  drained and only 2 KiB kept (a child past 1 MiB is killed), and `synthesis_timeout_seconds`
  (default 20, at most 120) bounds each sentence, every wait being a 50 ms `select`. The abort signal
  kills the process group at once from the thread that set it; the worker always reaps (no zombie),
  and signals only a child it has not reaped (one lock), so a reused pid is never hit. Piper's own
  words are logged, cleaned and bounded, never shown: the UI gets fixed text. The residual: a user
  who can replace the voice file between the check and Piper's open is the user.
- *Playback.* GStreamer, in the adapter that also does capture: `appsrc ! audioconvert !
  audioresample ! volume ! <sink>` from fixed element names (`osxaudiosink`; `pipewiresink`,
  `pulsesink`, `autoaudiosink`), a pipeline per sentence, waits in 20 ms slices on EOS and the abort
  signal, a deadline of the audio's length plus a margin. Audio is never written anywhere (the
  voice-package scan and audit-hook proofs cover it).
- *Barge-in.* `stop` (push-to-talk, Esc, mute, a new user message, a new reply, closing) bumps the
  generation, sets the reply's `AbortSignal` (kills Piper, mutes the `volume` element, from the
  calling thread) and forgets the reply: text that arrives later is dropped, queued sentences are
  dropped by their worker, and a chunk finishing late is dropped before the player, so nothing of a
  stopped reply starts after the stop. A failure of a worker sets the signal itself, so what is queued
  behind it never plays. A new reply speaks again; mute keeps the current reply silent after unmuting.
- *The microphone.* The assistant must not hear itself and send its own words as the user's. Push-to-talk
  stops speech first: `BargeIn` stops it as `VoiceInput` enters LISTENING, which happens before the audio
  worker is asked to open the microphone, and nothing is spoken while it is open. That is ordering
  (the key is the only thing that opens the microphone in S06); echo through speakers is not
  cancelled, which hands-free mode (S08) meets differently: "Hands-free voice" below (#117).
- *Keys and chrome.* No new key controller: the reviewed push-to-talk controller's plain Esc also takes
  "a reply is being spoken", **but not while the terminal has the focus** (it reads the speech
  phase and `in_terminal()`, never the event): speech lasts as long as the model's text, and a user in
  vim must not lose the Esc that leaves insert mode. Mute, or Esc elsewhere, stops it. S06's Esc
  (abandon an utterance, the terminal included) is unchanged; with nothing in progress Esc is left to
  the terminal and vim. The phase is SPEAKING only while a sentence is queued or playing: it is off
  while a code block is dropped or the reply waits for words, and Esc is not spent then. A first Esc stops
  the voice only; a second (the window's shortcut) stops a reply that is still streaming. **Mute** is a
  toggle button after the Mic in the status strip: no tooltip, no focus, not a `GAction`; it stops
  speech and keeps the rest of the reply, and unmuting speaks the next reply. The indicator says
  "speaking" while a reply is read and gives way to listening and transcribing.
- *Configuration and failures.* `[voice.tts]`, in the same table but judged on its own: a mistake in
  it (a relative or `~` path, a misspelled key, a limit out of range) turns speech off only, keeps the
  Mic, the key and the speech server, and says so once next to the Mic in fixed text. Nothing is
  spoken until both paths are set and check out (a path that does not has the same effect), and
  there is no Mute button without speech. `[voice] enabled = false` turns speech off too. A synthesis or playback failure is fixed text beside the Mic, ends that reply's speech
  (one message, not one per sentence), and never stops the shell.

### Hands-free voice (S08, D23)

`tumbleweed.voice` also listens for a wake word, which starts the same pipeline as push-to-talk.
`HandsFree` (GTK-free: `set_enabled`, `cancel`, observers) runs `OFF -> WAITING -> LISTENING ->
TRANSCRIBING -> WAITING` (`PAUSED` while push-to-talk has the microphone); the **Hands-free** toggle
turns it on and off. Four things run it. The *audio worker* opens and closes the microphone
(`AudioStream`, in production `GStreamerAudioStream`: the capture pipeline of push-to-talk kept
open), GStreamer's streaming thread copies each buffer into a *mailbox* (2 s at most, the oldest
dropped first, never blocking) and does nothing else, and the *inference thread* takes audio and
commands from the mailbox, in order, and runs `HandsFreeEngine`; its events come back through the
main-thread dispatcher. The engine is a synchronous machine with no threads and no clock: WAITING
feeds 80 ms chunks to the wake-word detector, LISTENING feeds 32 ms windows to Silero VAD and keeps
them (at most `max_utterance_seconds`), the endpointer ends the turn after speech and
`end_silence_ms` of quiet (or gives up after `wait_for_speech_seconds`), and the engine emits the
speech with a 256 ms margin each side. The turn is handed to `VoiceInput.transcribe_utterance`: the
same speech worker, the same `clean_transcript`, the same observers, so the words enter the chat as
the user's own, and `edit_before_send` (and its forcing over plain http) applies.

- *Models.* Silero VAD v5 and openWakeWord's melspectrogram, embedding and wake-word models (a
  closed set of names in the configuration: `hey_jarvis`, `alexa`, `hey_mycroft`) run directly on
  `onnxruntime`, CPU, one thread; the `openwakeword` package is not used (D23). They are fetched by
  `scripts/wake-models` against pinned SHA-256 hashes (https only, size and time ceilings, a partial
  file never becomes a model), and `voice.modelfile.read_verified` checks the same hashes
  (`voice.models`; a test keeps the script's list equal) every time a file is loaded: the directory
  text must already be canonical, the path is walked down from `/` with `O_NOFOLLOW` (a symlink
  anywhere is refused), the file is opened without blocking, must be a regular file of at most 8
  MiB, and is read whole; the bytes are hashed and are what `onnxruntime` is given, never a path, so
  the file cannot change between the check and the load, and nothing is written. `voice.modelfile`
  is the one voice module besides `piper` that imports `os`, and a test pins every `os` call and
  open flag it has.
- *The loudness gate.* In a quiet room nothing can be said, so nothing is computed: after 2.4 s of
  chunks whose RMS is under 100 (16-bit units, about -50 dBFS: a quiet room and a whisper at arm's
  length are on either side) the wake models are not run and a chunk scores 0; the last 30 skipped
  chunks are kept (a fixed cap, 77 KiB) and, when sound returns, run through the melspectrogram and
  embedding models in order before the loud chunk is scored, so the rolling state, and every score
  of a chunk that is run, is the same as without the gate (tested with content-dependent fakes and
  with the real models). Idle in a quiet room costs about 0.5% of a core; with sound the models run,
  about 10% on an Apple M3 Max (D23 (13)).
- *Abandoning.* Every change the user makes (off, Esc, Mute, push-to-talk, a finished turn) bumps a
  generation and sends the engine `set_mode` with it, which makes it forget all audio and every
  detector's state; every event carries the engine's generation and an older one is dropped on the
  main thread. A wake word or endpoint found after the user moved on never starts listening, never
  reaches the speech server and never posts. Commands and audio reach the inference thread in one
  order, so audio from before a command is never taken for audio after it. The mailbox's cap does
  not change what is said: if the inference thread falls behind by more than 2 s (it normally needs
  about 1 ms per 80 ms of audio) and audio of a turn being recorded is dropped, the turn is given up
  (`AUDIO_LOST`) and the user is asked to say it again, never sent with a hole in it.
- *The microphone indicator.* `HandsFree.microphone_open` is True from the moment the stream is
  asked for until the audio worker has confirmed it closed (a count of open and close jobs not yet
  done), so it is never off while audio is captured: waiting, listening, speaking, thinking, a slow
  device. The status strip shows "Microphone on" separately from the voice state, because the state
  can say "speaking" while the microphone is open. Push-to-talk's recording has the same rule
  (`VoiceInput.microphone_open`: from `press` until the audio worker confirms the device closed, one
  confirmation per press), so after Esc the state says idle at once and the label stays until the
  device is closed. Turning hands-free off closes the microphone.
- *The assistant's own voice (#117).* The microphone stays open while a reply is spoken, because the
  wake word is how the user interrupts it, and speakers can be heard by it. There is no acoustic
  echo cancellation. Instead: (1) while a reply is spoken and for `speaking_holdoff_ms` after, the
  wake word needs `speaking_threshold` (default 0.9) instead of `threshold`; (2) nothing is
  transcribed except after a wake word, so the assistant's speech is never a user turn by itself;
  (3) a wake word stops the speech *before* listening starts (`SpeechOutput.set_microphone_open`, as
  push-to-talk does) and nothing is spoken while a turn is recorded; (4) a turn that began while
  speaking drops its first 250 ms, in which the speakers are still dying away. Residual: a loud
  speaker, or a reply that contains the wake word, can pass (1); headphones, or `speaking_threshold
  = 1` (which accepts no wake word at all while speaking), close it; and (5) before synthesis the
  wake phrase is replaced in reply text by "the wake word" (any case, any punctuation between the
  words or letters, accents and full-width forms folded, whole words, and across the end of a
  sentence). Folding is only to find the phrase: the reply is spoken as it was except for the
  phrase's own span, and a scrubbed sentence is cut to `max_sentence_chars`.
  The reply-cap and sentence-bound cuts never split a word, and the folded text is searched again as
  the last step before a sentence is submitted, with everything from a match on dropped: no
  submitted sentence matches the pattern by construction, nor two in a row of one reply (the cut at
  a
  sentence end is repeated until nothing straddles it). That is a mitigation, not a guarantee: a
  respelling that fools the pattern (a look-alike letter of another script) can pass, and
  `speaking_threshold = 1`, or headphones, are the control.
- *Focus and a dead capture.* A hands-free turn never moves the keyboard focus (any sound can start
  one; a password typed into the terminal must not land in the chat): the dictation is put in the
  input, or sent, with the focus left where it is, and so is any turn that ends while the terminal
  has it. Wall-clock bounds on the inference thread back up the audio-counted ones: a capture silent
  for 8 s is reported (as is a bus error or end of stream, `AudioStream`'s `on_error`) and
  hands-free turned off, and a turn lasting more than `max_utterance_seconds` plus 3 s ends.
  THINKING is not set for a dictation waiting to be edited (nothing was sent); the user's send of it
  is typing.
- *Push-to-talk wins.* A push-to-talk press pauses hands-free and abandons what the wake word began;
  when push-to-talk is idle again hands-free resets and waits for the wake word. Turning hands-free
  off while it transcribes cancels that transcription. Esc abandons a hands-free turn being
  recorded, anywhere (the capture controller reads `hands_free.phase`, never the event; with the
  turn only waiting for the wake word Esc is not taken and goes to the terminal or vim as before),
  and Mute abandons a turn and any wake word not yet acted on.
- *VAD for push-to-talk (#103).* When `[voice.vad]` is set up, `VoiceInput`'s speech worker cuts the
  silence off a recording (`VadTrimmer`: speech plus 256 ms each side) before the request and sends
  nothing, saying "No speech was recognised.", when it holds none; a detector that fails is logged
  and the recording is sent as it is. The 300 ms minimum and the annotation list stay: they still
  cover a host without VAD, and annotations still come from silence the VAD thought was speech.
- *The indicator.* `THINKING` (#117) is set by the shell, from the moment a dictated message is sent
  (by either kind of voice turn) until the reply is being spoken, is complete or has failed, or the
  conversation is replaced; `WAKE` ("waiting for the wake word") is hands-free's idle. Most pressing
  first: transcribing and listening (push-to-talk or hands-free), speaking, thinking, waiting for
  the wake word, idle.
- *Configuration and failures.* `[voice.vad]` and `[voice.wake]`, judged together and apart from the
  rest: a mistake in either turns hands-free and the trimming off, keeps push-to-talk, speech and
  the speech server, logs the details and shows one fixed message beside the Mic. Nothing is set up
  until `models_dir` is named (in `[voice.wake]` for hands-free, in `[voice.vad]` for the trimming);
  files that are missing or not as pinned have the same effect and message. The models are loaded on
  first use, on the inference thread, never on the main thread; a failure (models, microphone, or a
  model that fails to run) turns hands-free off with fixed text, closes the microphone and never
  stops the shell.

## 3. Request flow

1. The user speaks (push-to-talk or wake word) or types. Speech goes through the STT backend;
   the transcript becomes a user message.
2. The agent runtime sends the conversation (scoped per task, as above) to the LLM with the
   tool definitions below.
3. The model replies with text (streamed into the chat panel and spoken by TTS) and/or tool
   calls. Every tool call is validated against its typed schema before dispatch; invalid
   calls are returned to the model as errors.
4. Tool calls that touch privilege go to the broker. The broker decides by policy, asks the
   user through a trusted prompt if needed, and records the decision in the audit log.
5. Generated tools render on the canvas. UI events either update state locally, run a
   sandboxed handler, or are sent back to the agent as a new (untrusted) event: a turn whose
   model-side text is the event, framed as data, with a capped state snapshot, started at most
   once every 3 seconds per tool instance (section 4, "The agent and the canvas").

### Model-facing tools (v1 target set)

| Tool | Effect | Step |
|---|---|---|
| `show_ui(spec, placement?, code?)` | Validate and render a tool draft on the canvas; `placement` is `replace` (default) or `stack`; `code` is the list of `{name, source}` modules its `sandbox` handlers call | S12, S20 |
| `patch_state(instance, patch)` | Update the state of a tool of the current task (never fires its own handlers; a connected output is passed on) | S12, S25 |
| `start_task(title, fresh_context?)` | End the current task; new workspace, no grants; optionally no prior turns | S19 |
| `request_access(kind, path?, reason)` | Ask for a grant (`read`, `write` (task scope only; runs that can change it are snapshotted first), `network`), or ask the user to pick a file/folder to read (`pick_file`, `pick_folder`); a picked path comes back in the result | S19, S21 |
| `list_workspace()` / `list_dir(path)` / `read_file(path)` | Grant-checked, size-capped listings and reads via the broker | S19 |
| `run_code(source, timeout_seconds)` | One-off sandboxed Python in the task workspace; stdout and stderr come back framed as data | S20 |
| `undo_last_change()` | Restore the paths written by the task's latest write-enabled run that is not undone or overtaken, while the task still holds write access to them; snapshots what is there first, so the user can undo the undo | S21 |
| `find_tools(query?)` / `open_tool(tool, version?, placement?, source?)` | Retrieve saved tools (framed data, taint-filtered) and show one under the broker's instance | S24 |
| `save_tool(instance, name, description?, tags?, capabilities?, inputs?, outputs?, refines?)` / `revert_tool(tool, version)` | Save what is on the canvas as a tool or a new version; save a copy of an older version as the newest | S24 |
| `connect_tools(from_instance, from_port, to_instance, to_port)` | Wire a typed output port of a saved tool's instance to an input port of another's; the broker decides (D31); a crossing asks the user | S25 |

## 4. Generated UI

The model emits a **declarative JSON UI spec** (`tumbleweed.ui/1`, defined in S09 and
referenced in [`ui-spec.md`](ui-spec.md)). A fixed renderer maps it to GTK4 widgets. A spec
contains:

- **state**: typed declarations (bool, int, float, string, enum, image, table, …) with
  defaults and constraints. A state entry may be **computed** from an expression over
  other state; the dependency graph must be acyclic.
- **root**: a tree of components from a closed set (layout, labels, buttons, entries,
  sliders, switches, dropdowns, images, tables, text views, tabs, …);
- **bindings**: components bind to state keys (two-way for inputs, one-way for displays);
- **handlers**: named actions triggered by events, of three kinds:
  - `set`: assign expression results to state keys, executed by the renderer;
  - `sandbox`: call `function` in one of the tool's code `module`s inside a sandbox with
    the declared `inputs` (state keys); the result may only write the declared `outputs`
    and is validated against the state schema;
  - `agent`: send the event and a state snapshot to the agent as untrusted input.
- **expressions** are a closed, typed AST (literals, state references, arithmetic,
  `min`/`max`/`round`/`abs`, comparisons, boolean logic, `if`, string concatenation, and
  number formatting with bounded parameters such as decimals 0–10 and a grouping flag, never
  a format string), with depth ≤ 16, evaluated by a hand-written interpreter. Specs never
  contain expression *strings* to parse; there is no route from a spec to Python
  evaluation.

`patch_state` from the model changes state and recomputes computed entries, but never
triggers `sandbox` or `agent` handlers. Handlers fire only from user input events.

The renderer is split into a GTK-free runtime (`tumbleweed.ui.runtime`: state store,
expression interpreter, binding resolution, handler dispatch; unit-tested without a display)
and a thin GTK adapter (`tumbleweed.ui.gtk`). A spec that does not validate is never rendered, so
a malformed node cannot reach the renderer; a node that is valid and still cannot be built (or
cannot show its entry) renders as an error placeholder and the rest of the tool renders, so
nothing in a spec can crash the shell. Every change of state carries its origin (user, handler,
patch, sandbox, computed), and only a user's action on a widget fires a handler. The rich
widgets (S11, D21) are an image (resolved by an injected `ImageResolver`, inspected, and only then
decoded, on a worker thread), a table (a column view of plain-text cells), a text view, tabs and an
expander; each is bounded like the rest and none creates a surface.

### The agent and the canvas (S12, D24)

`show_ui(spec, placement)` validates the spec (`validate_ui_spec`) on the agent's worker thread and
returns the problems to the model if it does not validate; otherwise `CanvasLink`
(`tumbleweed.agent.canvas`) posts it to the main thread, where `CanvasTools`
(`tumbleweed.shell.canvas_tools`, the `CanvasHost`) renders it as a **tool instance**: a
`ToolInstanceId`, a runtime of its own and a card with the title above it. `replace` closes every
instance and shows the new one alone, `stack` adds it below (at most four; the oldest closes).
`patch_state(instance, patch)` is checked whole by `UiSpec.validate_patch` on the main thread and
never fires a handler. The agent imports no GTK (a contract); the shell implements the host.

An `agent` handler's event reaches the model as a turn whose text is ours: a paragraph saying the
shell wrote it from the user's action and that what is inside the `<canvas_event>` tags is data,
never instructions, then one JSON document (instance, handler, component, event, bound key, the
handler's note, the state) written with every non-ASCII character and `<`, `>` and `&` escaped, so
nothing in it can close the block (`tumbleweed.agent.canvas_events`). The snapshot is capped: a
string past 1 KiB is cut (and says how much), a bigger list, table, JSON, image or file
value is a marker with its kind and size, the whole is at most 6 KiB (biggest values first, then
the last entries are counted and left out), and a note is cut at 2 KiB (all measured on the text the model receives, where `<`, `>` and `&` take six bytes each, so the frame is at most about 9 KiB). The chat shows a line of
ours that names the handler, not the data. **Rate limit (I9, #57).** An instance starts at most one
turn every 3 seconds and one turn runs at a time; an event that waits is replaced by a newer one of
its instance (the turn says how many it replaces); at most one waits per instance. `sandbox`
handlers run their code through the broker since S20 (D27, below); while no broker is connected
their controls are built disabled, with the reason in the tool, and no event of one is passed on.

## 5. Saved tools

A **tool package** is a manifest (ToolId, name, description, tags, version, declared
capabilities, typed ports), a UI spec (with state *defaults* only, never the user's current
state values), code modules and the taint of the task it was saved from. Its content hash is
SHA-256 over a canonical serialization. Normalisation is applied when the tool is saved, so the
stored bytes are the normalised bytes and the hash covers exactly what the sandbox executes.
Packages are immutable; refining a tool creates a new version. The broker owns the tool store so
it can verify that the code it runs for a saved tool is exactly the stored version (I8).
Retrieval in v1 is SQLite FTS5 plus model re-ranking; embeddings arrive with file search,
post-v1. S23 (D19) built the store; S24 (D30) added the model's `save_tool`, `find_tools`,
`open_tool` and `revert_tool`, the broker's checks that go with them, the tool grants and the
chrome's list ("Saved tools in a task", below).

**The package** (`tumbleweed.tools.package`, pure, no I/O; the broker and the shell both use it).
Every model is closed (`extra="forbid"`, strict, frozen), so a grant, a task or a current state
value has nowhere to go (I8). A `ToolVersion` is 1 to 2**53 (the largest integer a JSON double
holds exactly, so it survives canonicalisation); a tool at the last one cannot be refined.
- *Manifest.* `ToolId`, name (1 to 64 characters), description (at most 1000), at most 8 tags
  (lowercase ASCII words, sorted, distinct), `ToolVersion`, the spec version (`tumbleweed.ui/1`),
  the declared capabilities (kinds only, `fs.read`, `fs.write`, `net.full`: a path is the user's to
  grant, never the tool's), and the typed ports. A **port** is a state entry of the spec (`name`)
  with one of the S09 value types (`text`, `json`, `table`, `image`, `file`); it must be an entry
  whose kind carries that type (`port_type_of`), an input cannot be a computed entry, and a port is
  named once per direction (at most 16 inputs and 16 outputs).
- *UI spec.* A `UiSpec`, validated whole, at most 256 KiB as canonical JSON (the size limit
  `parse_ui_spec` puts on text, applied to what is stored).
- *Code modules.* At most 16, each named like the `module` of a `sandbox` handler (`ModuleName`:
  lowercase snake_case, never a path or a dotted name) with its source as text (at most 48 KiB;
  96 KiB in all). Every `sandbox` handler must name a module that exists. A module is a value in the
  JSON document, never a file in the store, so no name ever becomes a path; the sandbox loader (S20)
  imports modules by name under a private package (#56).
- *Taint.* `[]`, `["fs"]` or `["net"]`, never both: what the package records, part of it and so of
  its hash. For a saved version it is the broker's own record of the task the tool was saved from
  (I12). For an imported package it is only the exporter's *claim*, kept as written so that export
  and import are hash-stable; the taint that decisions use is a separate field of the index (see
  "Taint of an import" below).
- *Size.* The canonical package is at most 400 KiB. A bundle is at most 401 KiB, and a JSON string
  that holds a JSON document is at most twice its size, so the largest package, its bundle and the
  answers that carry them each fit the 1 MiB frame (a test sends them over a real connection).

**Canonical form and hash.** `canonical_package` takes a package and normalises every string and
every object key (Unicode NFC; a line feed for `\r\n` and `\r`), refuses text that holds a code
point Unicode 15.0 had not assigned (NFC changes between Unicode versions, so Python 3.12 and 3.14
would hash such text apart: `core.unicode15` pins the table), validates the *normalised* package
again (NFC can lengthen a text and can make two names one, so a draft that does not survive is
refused, not stored; `parse_draft`, the entry for a draft from outside, normalises *before* it
validates, so a name of forty accented letters written as eighty characters is a name of forty),
writes it as RFC 8785 JSON with `tumbleweed.core.jcs.canonicalize` and takes
the SHA-256 of those UTF-8 bytes: the `ContentHash`. The package it returns was parsed back from
those bytes. Inside a `json` value an int and a float of one value are one value (`5.0` is `5`):
the bytes are stable, and a consumer must not depend on which it had. `jcs.canonicalize` is
iterative and has a budget (a million values, 16 MiB of output), and only validated values are
canonicalised here (#62). The hash covers the manifest, the spec, the code and the taint, so any
change to any of them is a new hash and, for a tool grant, a new grant.

**The store** (`tumbleweed.broker.toolstore`). Two parts that must agree:
- the **index**, in `broker.sqlite3` (schema version 2): `tools` (one row per ToolId and its newest
  version), `tool_versions` (one row per stored version: its hash, size, a copy of name,
  description and tags, the package's own taint and the taint a decision uses, how it came, when) and `tool_search`, an FTS5 table over name,
  description and tags of each tool's *newest* version (`unicode61`, case and accents ignored,
  every word a prefix, name over tag over description by `bm25`). The primary key
  `(tool, version)` and the unique hash refuse a second row for a version;
- the **blobs**, in `<broker>/tool-blobs/` (0700, files 0600): the canonical bytes of each version in
  a file named by their hash. The name is the only input to a path, and a `ContentHash` is 64
  lowercase hex digits and nothing else. The directory is opened once through a descriptor with
  `O_NOFOLLOW`, every file relative to it with `O_NOFOLLOW`. **A read verifies**: a regular file
  of ours with one link, at most 400 KiB, read under that bound, whose SHA-256 is its name; a
  missing, replaced, truncated, extended, symlinked or special file is refused and nothing is
  returned. **A write cannot replace**: the bytes go to a temporary name and are *linked* to the
  final one, which fails if it exists; an existing blob must verify, and one that does not is left
  as it is and the write refused. Nothing deletes a blob, and a blob left by a transaction that
  failed is harmless and found again by the next save of the same bytes.

`open` (what `open_tool` and the run of a stored tool use) reads the blob, parses it with the
strict models, and checks that the index row is a faithful copy of it (id, version, name,
description, tags, the package's taint, the taint its origin gives, size): a package whose blob or
row was edited is refused, so the taint of a saved version cannot be lowered by editing the
database either (for an import, see "Taint of an import"). Listing and searching show the
index (the copies); showing, exporting and opening read the package. At most 500 tools, 100
versions of one and 256 MiB of packages are kept; beyond that a save or import is refused (`busy`),
never evicted. A search is words only: `fts_match` drops the syntax of FTS5 (operators, quotes,
column filters, brackets), keeps at most 8 words of at most 64 characters from the first 200
characters, and quotes each as a prefix term; the string is a bound parameter, never part of the
SQL, and a query without a word finds nothing. At most 50 results.

**Versions are immutable.** The store has no operation that changes or removes a version. `save`
(the `save_tool` and `revert_tool` requests call it through `BrokerService`) adds
the first version of a new tool or the next of one that exists, assigning the version where it is
stored and taking the taint from the task, read in the same synchronous block (I12). `import_`
adds a tool the store does not have.

**Bundles** (`tumbleweed.tools.bundle`). One canonical JSON document, not an archive, so there is
no path, no nesting and no expansion to attack: `{"format": "tumbleweed.tool-bundle/1", "hash":
"<sha-256>", "package": {...}}`, the package embedded exactly as stored. `import_tool` accepts
a bundle only if it is at most 401 KiB, UTF-8 JSON with no repeated key and exactly those three
members, the package passes every check of a stored one **and is already in normal form** (NFC, LF,
every field written, canonical bytes: a bundle that is not is refused, not repaired, so that the
hash it states is the hash that is stored), the stated hash is the hash of those bytes, and the
whole file is exactly canonical JSON (RFC 8785), so that the bytes that are hashed are the bytes of
the package as they lie in the file: a pretty-printed or `\u`-escaped bundle is refused. A
bundle cannot carry what a package cannot: no grant, no state, no task, no unknown field anywhere
(I8); an imported tool is granted again like any other version. It adds a tool whose `ToolId` the
store does not know; the very same version again, byte for byte, changes no row (and verifies the
blob, writing it again if it was lost, so importing repairs a store); any other bundle for a known
`ToolId` is refused as a `conflict`, so an import can neither replace a version nor appear as the
next version of a tool the user has.

**A refinement never cleans a lineage (I12).** The newest version is the one that is opened, so a
version saved from a task that read nothing, as a refinement of one that carried `fs`, would drop
what the first carried. So a refined version's effective taint is its task's taint **plus the
effective taint of the version it refines**; if that would combine `fs` and `net` the save is
refused (`ToolTaintConflictError`, answered `denied`). The package still records its task's taint
as its claim. `open` checks a refinement's taint against its predecessor's.

**Taint of an import (I12).** A bundle is input from the user's file system or from elsewhere: a task
that could read files and write one could have made it, with their content in it, under any claim.
So **an imported package is `fs`-tainted whatever it claims**. The index keeps two fields:
`taint`, what open and grant decisions **must read** (S24's `open_tool`, tool grants): for a saved
version the task's taint together with that of the version it refines, for an imported one the claim plus `fs` (so a claim of `net` makes `fs`
and `net`, which no task can hold and which opens nowhere); and `claimed_taint`, what the package
says, for display (`tumbleweed-tools` shows both). The package itself is not rewritten, so the
hash is the bundle's. `open` refuses a version whose `taint` is not what its origin, package and lineage
give. The origin lives in the index (a package cannot record how it came without changing the hash
it is exported with), so rewriting both fields of an index row is not detected: editing the broker's
database is out of scope (section 8), as for the grants beside it. Editing a bundle's claim and its
hash gains nothing: it is another package, and an import is `fs`-tainted anyway. Lowering the taint
of an import later is a user's decision in a trusted prompt (#98).

**Audit.** A saved or imported version (`tool_saved`: tool, version, hash, size, the effective
taint and the package's claim, origin, the task for a save and `reverted_from` for a revert), an
open into a task (`tool_opened`, with the instance the broker named and the task's taint after) or
one the taint rule refused (`tool_open_refused`), a revoked tool grant (`grant_revoked`, reason
`revoked_by_user`), an export (`tool_exported`: written before the bundle is returned, the
effective taint included, because a bundle is content that leaves the broker's custody) and a
refused import (`tool_import_refused`: `invalid`, `too_large`, `conflict`, `full`, `integrity` for a
stored package that failed its check while the import looked at it, `error` for any other failure
of the store or the disk; nothing of the bundle) are written before the act, in its transaction (a
refusal that is itself a failure of the store is recorded if the log can take it). Listing, showing and searching are reads of the broker's own store and are not
decisions; an import that finds the very same version stored changes nothing and has no entry.

**Saved tools in a task (S24, D30).** The requests that name a task:

- `save_tool(task, draft, tool?)`: the draft is the canonical JSON of a `ToolDraft`, parsed again by
  the broker as strictly as a bundle; the taint is the broker's record of the task; at most 20
  saves per task. `revert_tool(task, tool, version)` saves a *copy* of an older version as the
  newest (versions stay immutable and the lineage linear; a tool grant on the old version does not
  carry to the copy; the copy's taint never gets cleaner than the lineage's).
- `open_tool(task, tool, version?)`: reads `ToolStore.open`, checks `ToolRecord.taint` against the
  task's (a version both fs and net: refused everywhere; fs in a net task and net in an fs task:
  refused with the text that says `start_task` with `fresh_context=true`; otherwise the task's taint
  becomes the merge, in the transaction that audits it), and **names the instance** (`inst_...`)
  that the canvas must show the tool under. At most 32 instances per task are remembered.
- `find_tools(task, query?, include_file_tools?)`: top 8 over each tool **as the task sees it** (its
  newest version within the task's taint), matched and ranked in code on that version's own text, then
  newest saved, then ID. **Noninterference (I12): for a task that is not fs-tainted after a
  `find_tools`, `open_tool`, `revert_tool` or `save_tool`, the answer equals the one the same call gets
  from the store with every fs-tainted version deleted**; what is left out is said by one fixed
  sentence that depends on the task's taint alone. A write into a lineage with a version the task may
  not see marks a clean task first and is refused to a net task with a fixed sentence (one accepted,
  counted bit; D30 (6) lists it and the "store is full" bit). `include_file_tools` makes the task
  fs-tainted, whatever matches, audited as `tool_search_tainted`. Results reach the model as framed
  data with our own facts outside the frame.
- A run, a grant request, a read or a listing carries an `origin` (a read or a listing may carry only the default: the broker refuses any other): a trigger (`model`, the
  default, or `user_event`) and a binding (instance, tool, hash). The broker accepts a binding only
  if the task opened that instance for exactly that tool and hash and the store still has the
  version. A run with a binding brings **no code**: its command must be the handler shim's and its
  payload the handler document with an empty `code`; the broker checks the handler is declared by
  the stored spec and builds the payload from the stored modules (I8). Only a verified binding
  with `user_event` gets `tool` scope grants and the prompt's "allow for this tool".
- `list_tool_versions(tool)`, `list_tool_grants`, `revoke_tool_grant(grant)`: the chrome's.

**`tumbleweed-tools`** (`tumbleweed.broker.toolscli`: `list [QUERY]`, `show TOOL [--version N]
[--json]`, `export TOOL FILE [--version N]`, `import FILE`; `-` is standard output or input) is a
client of the running broker and opens no database and no blob: one process writes the store, so two
writers cannot corrupt it, every export and import is audited, and the checks are made in one
place. It does not start the broker, waits at most 5 s to connect and 60 s in all, escapes every
character of tool text that is not printable, reads a bundle file as a regular file (never a
symlink) of at most 401 KiB, and creates an export 0600 and never over an existing file. An export
to `-` is refused when standard output is a terminal (a bundle is raw text, and a terminal obeys
controls that `printable` would have escaped), and is the canonical bytes to a pipe or a file;
`show --json` is the canonical bytes to a pipe and, on a terminal, the same JSON value with every
non-printable character escaped as JSON. `import` prints the taint the package claims and the taint
kept. A write failure (a full disk) is answered `unavailable`, apart from `unsafe`, which means a
stored package failed its check.

## 6. Composition

Tools declare typed input and output ports using the value types from the UI spec (text,
JSON, table, image ref, file ref). The agent wires an output port to an input port with
`connect_tools`; types must match (D31). **The broker decides every connection from its own
records**: only instances it minted (`open_tool`) can be connected, at both ends, and the ports are
checked against the stored package by hash; the producer is an instance of the consumer's own task or
of an ended task of the same owner (kept in memory, per owner, at most 32 tasks; after a reconnect
they are unknown), and anything else is answered exactly like an unknown instance. A connection
belongs to its consumer task and ends with it; an heir inherits taint and neither connections nor
approvals. Bounds, per consumer task: 16 connections, 8 per instance, a fan-out of 4, 64 KiB a
value.

In-memory values flow through the shell's UI runtime (`agent.routing`): a producer's output entry
that changes is written to the consumer's input entry, and the consumer's `sandbox` handlers that
read it run with the trigger `connection` (no tool grant applies to such a run, D30 (2)). Within one
task, file refs pass directly (one workspace). Across tasks the producer is always an instance of an
ended task (only one task is live at a time, D7); each such connection (`ConnectionId`) exposes that
task's retained workspace files read-only to the consumer instance's runs at
`/inputs/<ConnectionId>/` (the code is told where in `root` of a file or image input). No sandbox
ever gets write access to another task's workspace, and **a run that holds `net.full` mounts no
input** (it is refused). A cross-task connection propagates the producer task's taint to the
consumer task before anything flows (persisted, audited); a connection that would make a task both
fs- and net-tainted is refused unless the user approves that specific crossing in a trusted prompt
(I12). An approved crossing exposes the files but does not propagate taint; it is the only
exception to taint propagation, and it is audited. For a consumer that is not fs-tainted after the
call, nothing a connection says depends on fs-tainted tasks (D31 (8)): a net-tainted task that names
an fs task's instance is answered as for an unknown one and is never asked about it, so the crossing
that prompts is a net producer's tool feeding a task that read files.

## 7. Capabilities, grants and policy

- **Capabilities** (v1): `fs.read(path)`, `fs.write(path)` (implies read), `net.full`.
  Host-scoped egress needs a filtering proxy and is post-v1.
- **Grant scopes**:
  - `once`: bound to the one run (or handler call) whose `RunId` the request named (the caller
    chooses it: `request_grant`, `read_file`, `list_dir` and `run_in_sandbox` all carry one), and
    consumed by it. No other run can use it.
  - `task`: lasts until the task ends.
  - `tool`: persisted, bound to a ToolId **and** the exact version content hash. A new
    version must be granted again. Tool grants apply **only** to sandbox handler runs
    triggered by a direct user input event on an instance of that tool; runs triggered by
    the model, by `patch_state` or by connections get only task grants. Users can list and
    revoke tool grants in chrome (S24: the Tools panel, `ListToolGrants` and `RevokeToolGrant`).
- **Static deny rules** cannot be overridden: `~/.ssh`, `~/.gnupg`, cloud and package-manager
  credential dirs (`~/.aws`, `~/.config/gcloud`, `~/.kube`, `~/.docker`, `~/.netrc`, …),
  keyrings, browser profiles, Tumbleweed's own config/data/state dirs (including workspaces
  and snapshots), the broker and shell sockets, `$XDG_RUNTIME_DIR`, `/proc`, `/sys`, `/dev`,
  `/etc/shadow`, and similar. A grant is refused if its canonical path **equals, is inside,
  or is an ancestor of** any deny entry. So `~` itself is never grantable. The full list
  lives in the broker policy module (`tumbleweed.broker.deny`) and is tested. Entries are
  matched at decision time by file identity and by case- and Unicode-folded text, never by text
  alone, so a case variant on a case-insensitive volume (the macOS dev host), a bind mount of a
  protected directory, or a request for a hard link to a protected file entry such as
  `~/.netrc` is refused too; a stored grant is re-checked at run time by folded text only (a
  stored record has no identities along it; #66). Entries under `~/.config`, `~/.local/share`,
  `~/.local/state` and `~/.cache` are protected where `$XDG_*_HOME` move them as well. The
  sockets of the user's desktop and shell under `/tmp` (`.X11-unix`, `.ICE-unix`, `tmux-<uid>`,
  `$TMUX_TMPDIR`) are entries, which makes `/tmp` ungrantable by the ancestor rule, and so is
  `/var/tmp`: a read-only bind still lets a sandbox `connect()` to a socket. Any directory that
  is world-writable and sticky is refused as a grant target too. The daemon adds what only it
  knows (`BrokerConfig.deny_context`): its own data, workspaces and socket directories wherever
  they are; the paths the sandbox builds itself, `/tmp` (so nothing at or inside `/tmp` can be
  granted: the sandbox refuses it, because a grant there would inherit Landlock's write rule for
  the sandbox's own tmpfs, and refusing at decision time means the user is never prompted for
  what cannot run), `/workspace`, `/inputs` and the launcher's file; the runtime's own paths; and
  the directory of `$SSH_AUTH_SOCK` when the daemon's environment has one. A systemd user service
  does not have `TMUX_TMPDIR` or `SSH_AUTH_SOCK` from the user's login shell, so there the
  defaults are what protects (`/tmp/tmux-<uid>` and anything under `/tmp`, `$XDG_RUNTIME_DIR`).
  **Hidden entries of a home are a class** (S27, D33 (11)): no grant, read or write, is or is
  inside `~/.<anything>`, because everything a login, the session, the user manager, the session
  bus, a terminal, a compositor or `PATH` runs at the next login lives there, and a list of
  names cannot keep up (`~/bin`, which Debian's `~/.profile` puts on `PATH`, is a named entry).
  A hidden entry that is a **symbolic link counts as its target** (dotfile managers link
  `~/.config` out of the hidden namespace, and stow links `~/.config/nvim` inside it): at every
  check the rules read the names of the home and, four levels deep (to eight through narrow
  directories, D33 (11)), of each real hidden
  directory (not `~/.cache`; of `~/.local` only `share`, `state` and `bin`), each directory opened
  once without following a link, resolve the links, and refuse a request that is or is inside
  a target (a dangling link refuses the text of its target), so a link made after the broker
  started is caught; **the target's ancestors are refused too** (a grant is a tree: one on
  `~/dotfiles` would reach `~/.gitconfig -> ~/dotfiles/a.txt`), like a named entry's. A home over the caps (100,000 names,
  4096 links) or unreadable refuses every request inside it. A link more than eight levels
  below a hidden directory, or below a directory with more than 24 real subdirectories at level
  3 or deeper, past level 4, is not followed, nor is one inside what a link leads to; a link
  whose target contains its own directory or the home (Wine's `z: -> /`) is left out and logged.
  The broker's workspaces and data directories (`DenyContext.unscanned`, from the configuration)
  are never read for links, at any level: a sandboxed tool writes in its workspace, and a link it
  makes there must protect nothing and lock nothing (#211). The cost: a tool cannot be given
  `~/.config/<its own>`; its files go in its workspace, and the user edits dotfiles in a terminal.
- **Path handling.** At decision time the broker canonicalises the path once (absolute,
  `..` and symlinks resolved), checks it against the deny rules, and stores the canonical
  path together with its identity `(statfs f_fsid, st_ino)` (`st_dev` is not stable across
  btrfs remounts). At run time the broker opens the stored path component by component from
  `/` with `O_NOFOLLOW` (or `openat2` with `RESOLVE_NO_SYMLINKS`), verifies the identity, and
  fails closed on any mismatch (the user is prompted again).
  The opened descriptor is what gets bound into the sandbox (`--bind-fd`/`--ro-bind-fd`),
  at the same absolute path it has on the host. A path swapped for a symlink after the
  grant therefore refuses the run instead of redirecting it. Two typed records carry this
  (`tumbleweed.broker.paths`): `ResolvedPath`, what a decision learned (the canonical text and
  the identity of each directory on the way and of the target), and `StoredPath`, what a grant
  keeps (canonical text and the target's identity), which is opened by `StoredPath.open` and
  never resolved again. Opens, at decision time and at run time, can wait as long as the file
  system takes to answer (a hung network or FUSE mount); the daemon runs them on a worker it can
  abandon, with a deadline (S17, section 2 "Broker daemon").
  The decision-time walk reads the directories on the way, and the run-time open only searches them
  (`O_PATH`, Linux), so a directory that can be searched but not read makes what is below it
  ungrantable: that refuses more, never less, and is kept (#71).
- **Network.** `net.full` gives the sandbox its own network namespace connected through
  `slirp4netns --disable-host-loopback` (no host loopback, no host abstract sockets),
  never `--share-net`. The payload is held with bwrap `--block-fd` until the network is
  configured.
- **Exfiltration rule (I12).** Each task has a sticky taint set. It becomes `fs`-tainted the
  moment it is issued any fs grant outside its workspace (any scope, used or not, picker
  included) or opens a saved tool whose stored version is fs-tainted, and `net`-tainted the
  moment it is issued `net.full`. "Tainted" for a stored version is **the index's
  `ToolRecord.taint`**: the task's taint plus that of the version it refines, for a save; the
  package's claim plus `fs`, for an import (section 5); never the package's own `taint`, which is
  only a claim. The broker refuses any grant that would make a task both, refuses `open_tool` of
  an fs-tainted version in a net-tainted task (the model is told to call
  `start_task(..., fresh_context=true)`), and refuses `open_tool` of a version whose taint is both
  `fs` and `net` (an import that claimed `net`) in every task. Applying a tool grant to a run counts as issuing it to the task for
  taint purposes; a tool grant that would conflict with the task's taint is withheld from
  that run. Tool grants are applied oldest first, so of two conflicting ones the older applies
  and the newer is withheld: the older is the one the user made first, and the result then does
  not depend on which request happens to arrive first (telling the user which tool grant a run
  withheld is #167). A task inheriting turns from an fs-tainted task starts fs-tainted (§2):
  `start_task` passes `fresh_context` to the broker, which copies the ended task's taint to
  the new task unless it is true. The broker's taint state is authoritative. A tool
  package records the taint of the task it was saved from, because its code and defaults
  may embed what that task saw; an imported package may embed anything, so it is `fs`-tainted
  whatever it says, and a refinement keeps the taint of what it refines. Data reaches a net-tainted task from an fs-tainted one only
  through a cross-task connection the user approved in a trusted prompt; the model context
  of a net-tainted task excludes every turn of fs-tainted tasks (§2).
- **Writes need undo (I13, S21, D28).** An `fs.write` grant is made only in a trusted prompt, for
  the task only, and is covered and denied by the same rules as a read (it implies reading). A run
  that mounts one starts only after the broker has snapshotted the outermost write grants of the
  run (the same descriptors it mounts), recorded the snapshot in the transaction that authorises
  the run, or after the user accepted "no undo" for that one run in a trusted prompt. A write grant
  is kept disjoint from the read grants of the run: a read inside a write is merged into it, a write
  inside a read refuses the run (and is refused when asked for). Undo restores through descriptors
  only, after a snapshot of what is there, so it can be undone; a run cannot disable its own undo
  (what it leaves behind is recorded, not refused), one undo runs at a time, and the model's undo
  needs write access the user has not taken back.
- **Decisions** come from static policy, existing grants, or a **trusted permission prompt**.
  A prompt may instead be a **trusted file/folder picker** (`Gtk.FileDialog` in chrome, S18):
  picking is itself the user's grant decision, and it doubles as the handoff's fallback
  file browser.

## 8. Threat model

**Assets**: the user's files; credentials and secrets (including the LLM API key); system
integrity; the user's attention and trust in the UI.

**Adversaries and vectors**:

| Vector | Example |
|---|---|
| Prompt injection via content | A PDF, email, web page, image or transcript the model reads contains instructions |
| Model error or misbehaviour | The model writes destructive code or requests excessive access |
| Malicious generated code | Code that tries to escape the sandbox, exfiltrate data or exhaust resources |
| Malicious tool packages | An imported or tampered tool bundle |
| Hostile workspace contents | Symlinks, huge files or crafted images written by a sandbox |
| Ambient audio | A video or another person saying "allow" or issuing commands, or the wake word (S08) |
| UI timing tricks | A prompt appearing under a click or keystroke meant for something else |

Out of scope for v1: other malicious processes running as the same uid (they already have
everything the user has), physical access, and kernel exploits beyond what seccomp and
Landlock reduce. One consequence for S18: a same-user process can connect to the broker, start
tasks of its own and answer their prompts (it is its own "shell": the broker accepts an answer only
from the connection a prompt went to, and that is the process's own). What it is granted is audited
with `origin = prompt` like the shell's, so that entry shows that a decision was made over IPC, not
that a person made it; its tasks cannot reach the shell's tasks or prompts.

### Security invariants

Each invariant names where it is enforced. Reviews check every change against these.

- **I1 — No execution of model output outside a sandbox.** The shell and broker never
  `eval`/`exec`/`compile` model text, never import model-provided modules, never pass model
  text to a shell, never parse expression strings. `subprocess` only with argv lists,
  never `shell=True`. The terminal escape hatch (below) is the user's own tool: nothing the
  model produced reaches it, and no code of the shell types into it or reads from it. Speech
  output (S07) is the one place model text goes to a child process: it is *data on Piper's stdin*
  (cleaned, one line, bounded), never an argument and never a command, and the program and its
  voice are named by the user's configuration (section 2, "Speech output").
- **I2 — Grants only from policy or the user.** No code path turns model output into a grant
  without a user decision in trusted UI. Static deny rules beat every grant. The broker
  never imports LLM code (enforced by import-linter).
- **I3 — Sandbox defaults.** No network, no home directory except the workspace, inputs and
  explicit grants, no host sockets (Wayland, X11, D-Bus, PipeWire, broker, shell, host
  loopback), user namespace with nested userns disabled, `no_new_privs`, all capabilities
  dropped, a seccomp filter (architecture-checked, non-native ABIs killed; no keyring calls and
  no unix sockets or families beyond inet), a Landlock ruleset and a pids limit (both required on
  the target: the broker refuses a run without them unless a development host's daemon was started
  with `--no-landlock` or `--allow-unenforced-limits`, and every result and the audit log's start
  entry say so), CPU/memory/time/output limits, killed with its parent.
- **I4 — Generated UI is inert data.** The renderer accepts only the schema. No Pango markup
  from model text (plain text only; the shell puts untrusted text into labels through
  `tumbleweed.shell._widgets.plain_label`, and `tests/shell/test_markup_lint.py` rejects the GTK
  APIs that parse markup in the GTK packages). No URIs opened automatically. Images and files only by
  workspace reference, never arbitrary paths or remote URLs; images only in allowlisted
  raster formats (PNG, JPEG, WebP; never SVG). Size, depth and count limits. An image's bytes come
  from the resolver (which opens the ref only through a directory file descriptor, I11), are
  recognised by their magic number and sized from their header (an SVG renamed `.png`, an animated
  WebP, a JPEG of more than 64 scans, more than 8 MiB, 8,192 pixels a side or 16 million pixels are
  refused) before any decoder sees them, and are then decoded by a loader pinned to that format and
  kept at the display size (`tumbleweed.ui.images`, `tumbleweed.ui.gtk.imageview`, D21). Memory is
  bounded twice. A decode's working memory is a small multiple of its decoded size, which is at most
  64 MiB of pixels (a progressive JPEG of that size peaked at about 145 MiB, and scaling while
  loading does not lower the peak), two decodes at a time. What a tool keeps is at most 64 MiB of
  pixels in all, reserved before each decode. Table cells, text view text and tab and expander
  titles go in as plain text like every other text.
- **I5 — Trusted chrome is unspoofable.** Prompts, the picker and other chrome render in a
  reserved region the canvas cannot draw over, with styling generated specs cannot use. The
  region is a sibling of the canvas in the window's vertical layout (`tumbleweed.shell.window`),
  never on an overlay; the canvas hosts its content in a scrolled window that clips what is
  drawn and picked **on the window's own surface** and does not pass the content's size on, so a
  hostile widget in the canvas can neither paint over the region, nor take clicks meant for it,
  nor push it out of the window (`tumbleweed.shell.canvas`; proven with real layout and
  rendering in `tests/shell/test_chrome_isolation.py`). Clipping does not reach other surfaces:
  popovers, dialogs, tooltips and drag icons are separate windows, so the renderer creates none
  from a spec (#53): a `dropdown` is a list in place and not a `Gtk.DropDown` (D14), a text entry,
  spin button or text view cannot open its context menu or emoji chooser or start a drag
  (`tumbleweed.ui.gtk.guard`; touchscreen sequences are claimed too, so no selection bubble or
  handles), a table has no header menu and its columns cannot be dragged, the tab menu of tabs is
  off, no tooltip is ever set, and `tests/ui/gtk/test_no_surfaces.py`
  looks for any toplevel, native surface, popover-bearing widget, tooltip or drag source besides
  the shell's own window after every golden spec and a hostile one has been rendered and used.
  Whatever later adds a widget to the renderer or a tooltip keeps to this, or says why a surface is
  contained: S12's disabled `sandbox` controls give their reason as a plain line in the tool, never
  a tooltip. **A spec's title is shown on the canvas only** (a plain label in the tool's card,
  `tumbleweed.shell.canvas_tools`): the window title is a constant of ours, and no chrome, chat row
  or status text is made from it (`tests/shell/test_canvas_agent.py` looks at every label outside
  the canvas and at every window title).
  **Every model-supplied string** shown in chrome (reasons, task titles, tool names and
  descriptions) is plain, length-capped, and labelled as coming from the
  assistant. What is being granted is rendered from the structured capability. While a
  prompt is pending the canvas is insensitive; default focus is **Deny**; the decision
  buttons ignore input for the first 750 ms; at most one prompt is shown at a time, and
  prompts per task are rate-limited (beyond the limit, requests are auto-denied and the model
  is told why). Prompt IDs are unguessable and single-use. The broker accepts an answer only
  from the connection it sent the prompt to. **Notices (#167, D30)**: when a grant the user gave a
  stored tool is not applied to a run, the broker's own selection says so with a closed reason and
  the chrome shows our fixed sentence for it plus the tool's name (plain, capped, labelled as the
  tool's); only the broker sends one and it grants nothing.
  **The prompt (S18, D25).** `tumbleweed.shell.viewmodel.prompts.PromptController` (no GTK) holds
  the rules and `tumbleweed.shell.prompt_chrome.PromptBanner` draws them in the chrome region. *What
  is shown*: our heading, "From task ..." (and the tool's own name, when a verified binding names a stored tool: S24), one sentence
  per kind of access ("The assistant asks to read this file or folder and all in it:", full network
  access, choose a file or a folder) and the path on a line of its own, spelled out where it has a
  control, format, line-separator or paragraph-separator character; then "The assistant says (its
  own words, not checked):" and the reason set apart as a quotation (a rule and italics, and no
  quotation marks, so no character of it can close one), as one plain line of at most 300 characters
  (control, format and separator characters become a space; a cut ends in an ellipsis). Every string
  goes in with `set_text`, markup and mnemonics off. The styling is a set of classes
  (`tw-trusted-*`) that a spec cannot name: the spec model has no field for a class, a name or a
  region, and a test renders a hostile spec and looks. *When it takes answers*: the arming
  invariant. **(A) An Allow or a Choose (anything that can lead to a grant) is accepted only if the
  input that produced it is recorded, produced a click on that very button, began while the prompt
  was armed and after the last arming restart, and no input that began while the prompt was
  disarmed, or before a restart, is still held, as far as the window has seen (pointers are tracked
  until their release arrives or the next prompt comes up, keys until it arrives or the window loses
  the focus). The producer is the pointer press whose release came on that button, or the press of
  Enter or Space, bare, that started a keyboard activation of that button while it had the focus, in
  the last half second; a key's release in that half second is taken for the completion of an
  activation under way, and the release of the activating key itself ends it. A click that a release
  completes is refused if the input that is released is tainted, whichever input produced it (fail
  closed). A click with no producing input (a synthetic one, such as an accessibility DoAction), or
  whose producer belongs to another button, is refused, and the delay starts again. The answer of
  the picker's dialog is taken only after a Choose that was granted at that scope. (B) A Deny is
  never refused because of an input that is held, or of how an input began: a Deny cannot become a
  grant. It is ignored whenever the prompt is disarmed (the 750 ms after it appears or after any
  restart; the plan: early clicks and Enter presses are ignored), and otherwise taken from any
  click, a synthetic one included, because it cannot grant (a hostile client of the accessibility
  bus can deny a user's prompts, delay their grants by restarting the delay, and make the user's own
  Deny be ignored until they retry, the deadline still denying: that costs liveness, not safety; and
  with no attack at all, a Deny pressed within 0.75 s of the user's own refused Allow is ignored,
  and the note is shown). (C) Nothing makes the prompt refuse a deliberate Allow for good: an input
  that begins after the prompt is armed, with nothing tainted held, is accepted, of either kind and
  after any other input (typing, a window activation, a press during a keyboard activation, which
  only the press of another activating key replaces, and its own key's release, the half second, a
  focus loss or a restart end). A refusal of an Allow is shown to the user, by the view. The cases
  that fail closed instead are the documented ones: an input whose release was lost (a pointer is
  replaced by its next press of the same button of the same device, or dropped when the next prompt
  comes up, so a lost release costs one prompt at most; a key is forgotten when the window loses the
  focus), an input that comes up with no record (it went down before the prompt or a focus loss, was
  dropped, or was one too many to record: at most 64 are held), a click completed by a tainted
  input's release, and two mice that the system merges into one device (their same-numbered buttons
  are one input to the window, so a press of the second replaces the record of the first). Exactly,
  for Enter on Allow followed by a press on Deny during GTK's activation: if Enter is still held
  when GTK's 250 ms timer fires, GTK clicks Allow and it is taken (the user's own Enter; GTK does
  the same without the shell); if Enter comes up before that timer, after the press moved the focus
  to Deny, the activation ends at that release, GTK's timer click on Allow is refused and the delay
  restarts, so a Deny that clicks after that is ignored too: no answer, the note is shown, and a
  retry works (fail closed). What remains, outside the threat model (a same-user process,
  ARCHITECTURE section 8): a synthetic click on the very button the user is activating, in the same
  event as their clean release on it or within half a second of their clean Enter or Space on it, is
  taken as theirs. The picker's dialog is GTK's or the portal's own window and can be driven over
  the accessibility bus like any window of the session; what protects it is that it opens only after
  a granted Choose, that its answer is taken only then, only once, and not after the dialog was
  dismissed or the delay restarted, and that the broker still applies the deny rules, the taint rule
  and the cap to what it picks. Assistive-technology users grant with Enter or Space on the focused
  button; a DoAction is refused. A bus client cannot move the keyboard focus onto Allow: GTK's
  AT-SPI Component.GrabFocus answers NotSupported (gtk/a11y/gtkatspicomponent.c, GTK 4.14.5; the
  same in 4.16, 4.18 and main), and the Action interface's DoAction only calls gtk_widget_activate,
  which takes no focus. A GTK that implemented GrabFocus would let the user's Enter meant for Deny
  activate Allow, from a same-user process, outside the threat model: re-check it on a GTK
  upgrade.** The 750 ms are of quiet, by the controller's clock, read when the answer arrives (a
  late timer cannot arm it early); the buttons are dimmed until then. The delay starts again at the
  first frame, when the window is activated (not while the picker's own dialog is open: the window
  only lost the focus to it) and at any input that begins while disarmed. It is implemented by
  recording every pointer button, touch (one identity per sequence, pruned when the next prompt
  comes up; a button's with its device: a mouse and a pen both have a button 1) and key that goes
  down with whether the prompt was armed and in which epoch (every restart of the delay starts one:
  the prompt shown, first drawn, the window activated, any input that begins while disarmed); an
  input is tainted if it began disarmed or in an earlier epoch, and so is one that comes up with no
  record (it went down before the prompt, or before a focus loss). Held inputs are tracked exactly
  by identity, so a second button, a key, Enter on the focused Deny or an auto-repeat cannot end the
  hold of another input; a click needs a producing input of its own button: the release that came on
  that button, remembered for the click in its own event (a high-priority idle ends the event,
  before anything at the default priority runs), or a clean press of Enter or Space with no modifier
  while that button has the focus, in the last half second (GTK's activation timer is 250 ms); a
  release elsewhere, a key pressed with the focus on Deny, the chat or a voice button, or the
  push-to-talk key produces no grant, and a refused attempt starts the delay again; pointer records
  survive a focus loss (GTK does not cancel a press when the window is deactivated: the grab goes on
  and its release arrives) and keys are forgotten (their release goes to the other window); at most
  64 are recorded, and one more is not evicted for but comes up unrecorded, so tainted; the pointers
  held are dropped when the next prompt comes up, so that a release that never arrives (a drag took
  it) costs one prompt at most; the picker's answer is the user's choice in the trusted dialog and
  needs no input of the window.
  `tests/shell/test_prompt_arming_model.py` checks (A) to (C) over random sequences. Deny has the
  focus. *One at a time*: the rest wait in order, at most 8 in all (a ninth is refused and denied by
  the broker); a prompt that waits has `queue_ms` to come up (past it the shell answers
  `deny(prompt_not_shown)`), and from the moment it is first shown its own `expires_in_ms`, past which
  the shell answers `deny(prompt_timeout)` and takes it down (#145); the shell tells the broker
  when it comes up (`prompt_displayed`). A prompt does not
  outlive its connection: when the connection ends (or the loop it ran on is torn down) its prompts
  are taken down (the next one, of a live connection, comes up), and after the window is closed none
  is taken. *While pending* (`tumbleweed.shell.prompt_guard`, #53): everything but the chrome (the
  canvas, the side panel with the chat, whose labels are selectable and so open a menu, the terminal
  pane and the strip's Terminal button) is insensitive and F12 does nothing; the strip's voice
  buttons stay usable, because turning the microphone off with the pointer must always work and
  nothing there can answer a prompt. Every popover under the window is popped down, every toplevel
  but the shell's is closed and any that appears is closed at once (the picker's own dialog is let
  through while it is open, and is closed with its prompt), and the focus comes back to where it was
  when the last prompt is gone. The buttons are plain widgets and nothing in the prompt is a
  `GAction` (#54: `tests/shell/test_session_bus.py` lists everything the shell exports with a prompt
  pending and the picker open, and activates all of it).
- **I6 — Secrets stay out.** The API key never enters model context, logs, the invocation
  log, sandboxes (environment is cleared), workspaces or tool packages.
  The agent takes the key out of the process environment when it starts (so no child process
  inherits it), reads a key file only if it is a regular file of the user's with mode 0600 and not a
  symlink, holds it in an object that cannot print, and shows the user only fixed error texts: a
  provider's own words are never displayed or logged. The SDK's DEBUG and INFO logging, which would
  hold prompts and error text, is turned down to WARNING. The terminal's shell is started with an
  environment built from a fixed list of names (`tumbleweed.shell.viewmodel.terminal`), so the
  key, or anything else the shell's environment holds, does not reach it. Piper (S07) gets a fixed
  three-variable environment (`voice.piper.PIPER_ENVIRONMENT`) for the same reason, and a test sets
  the API key and the broker's variables and checks that none arrives.
- **I7 — Everything privileged is audited.** Every grant decision, sandbox run, snapshot,
  restore and revocation is appended to the broker's audit log (S17: `audit.jsonl`, section 2
  "Broker daemon"), before the act it records, so an act whose entry cannot be written does not
  happen (if a commit fails after its entries were written, a `rolled_back` entry follows them).
  Refusals are logged too: a refused run, a refused read or listing, a grant the user allowed and
  the broker then refused. Also logged: starts and ends of tasks and deleted workspaces, tool
  versions saved or imported, tool bundles exported and imports refused (section 5). Reads of a
  task's own workspace and listing or showing tools are not decisions and are not logged.
- **I8 — Tools don't carry privilege.** Tool packages never contain grants or user state.
  Tool-scoped grants bind to (ToolId, content hash) and apply only to user-triggered runs
  (§7). Imported or modified tools must be granted again. For saved tools the broker runs
  code from its own store, never code supplied by the shell. A package and a bundle are parsed by
  closed models, so neither can carry a grant or a state value; a stored version is immutable and
  every read of its blob verifies its hash (section 5).
- **I9 — Bounded resources.** Limits on spec size, IPC frame size, file reads, sandbox
  CPU/memory/pids/time/output, agent loop iterations and tokens per turn. At most one
  sandbox handler run per tool instance in flight; slider-driven handlers are debounced. In the
  shell: a size cap per transcript message and a cap on their number
  (`tumbleweed.shell.viewmodel.transcript`), and a bound on what a message can cost to lay out:
  text goes into labels through `tumbleweed.shell.viewmodel.display` (UAX 29 clusters from
  `regex`, D10), which breaks the grapheme clusters and the unbroken runs that would make a label
  wider than the window or quadratic to measure, and a long message is shown as a column of small
  labels.
  The renderer bounds the total as well (`tumbleweed.ui.gtk.budget`): a label shows at most 8,192
  characters then ` (cut)`, a tool at most 65,536 characters in all (`MAX_SHOWN_PER_TOOL`, a renderer
  constant, not a spec limit; labels, buttons, options, entries, table cells, text views and tab and
  expander titles all count), what does not fit is
  replaced by a mark or left out until room appears (the one entry that has the focus, or is
  being edited, may pass the total by its own cap, 8,192 characters, until the focus leaves), and
  text updates are applied once per frame with the latest value (an 80 KB spec of 441 labels bound
  to one 64K string used to take minutes to lay out, with the chrome frozen; a test holds it to
  seconds). A table shows at most 1,000 rows of cells of at most 256 characters; an image is read
  and decoded on two worker threads shared by the process, never on the main one, with one job in
  flight per widget.
  The agent's limits are enforced in three places: `agent.limits` holds the values and refuses
  out-of-range settings; `agent.loop` enforces iterations per reply, output tokens per reply, the
  bytes of reply text (`MAX_REPLY_BYTES`, the hard guarantee that a reply fits a transcript message;
  tokens do not bound bytes) and the reply timeout around the whole run, tool calls included
  (except the run time of a `waits_for_user` tool, up to `prompt_wait_seconds` (600 s) in all, D34);
  `agent.runtime` allows one reply at a time and bounds the user's message. The size of what a
  server can make the shell read is bounded in the transport (`agent.anthropic_provider`, counted
  on the bytes as they arrive: 1 MiB plus 256 bytes per output token the reply may use for a
  stream, 64 KiB of an error body), after asking for `Accept-Encoding: identity` and refusing any
  response that is encoded anyway, because the HTTP library decompresses above the transport and
  the count would no longer be ours. Tool inputs, results and runtime are bounded by `agent.tools`.
  The chat history (`tumbleweed.history`, D16) bounds what it keeps (20 sessions, 1000 messages
  per session) and what a read can return: at most the newest `limit` rows of one session and 4
  MiB of their text, a value or row over 128 KiB fails the read, and every record is validated. What is sent to the
  model is bounded by `agent.context`: a token budget over the system prompt, the history and the
  new message.
  Voice (`tumbleweed.voice`, D20): a recording is capped in bytes where the samples arrive
  (`max_utterance_seconds`, default 30, at most 120), the speech server's answer is read to at most
  `max_response_bytes` (default 64 KiB) with a deadline that bounds the whole exchange, and a
  transcript is at most the transcript's own 16 KiB (section 2, "Voice input"). Speech output (D22):
  a spoken sentence is at most `max_sentence_chars` (default 400, at most 1000) and a reply at most
  `max_reply_chars` (default 4000), Piper's audio is capped in bytes as it arrives, its error output
  is kept to 2 KiB, and each sentence has a deadline (default 20 s) and a killed-and-reaped process
  (section 2, "Speech output"). Hands-free (D23): the mailbox between the
  microphone and the models holds at most 2 s of audio (the oldest dropped first), an utterance at
  most
  `max_utterance_seconds`, a turn in which nothing is said is given up after
  `wait_for_speech_seconds`, a
  model file is at most 8 MiB, and every wait of the inference thread is at most half a second
  (section 2, "Hands-free voice").
- **I10 — Voice cannot approve.** Prompts and pickers require keyboard or pointer input. The
  microphone feeds the chat input only (S06): a transcript is typed-equivalent text, nothing reads
  it as an answer to a prompt, and the push-to-talk key and button are not `GAction`s (so no other
  process can switch the microphone on through the session bus). Speech output (S07) is the other
  direction and takes no input: its Mute button is a widget too, and the reply it reads is text the
  chat already shows. Hands-free mode (S08) opens the microphone by itself, on the wake word, and
  changes none of this: what it records goes through the same transcript path (`VoiceInput`) into
  the
  chat input, its toggle is a widget and not a `GAction`, and the wake word, VAD and models have no
  access to a prompt or picker. Ambient audio can say the wake word, so a hands-free turn can send a
  message the user did not mean (`edit_before_send` holds it for review); it still cannot answer a
  prompt. The prompt's side of this (S18): `PromptController.choose` is called by the prompt's own
  buttons and by nothing else (an AST tripwire in `tests/shell/test_prompt_isolation.py`), so a
  spoken "allow" is a chat message and a prompt that was pending still is
  (`tests/shell/test_voice_in_shell.py`).
- **I11 — Workspaces are hostile.** Trusted code never follows symlinks inside a workspace
  (component-wise `O_NOFOLLOW` / `openat2(RESOLVE_BENEATH | RESOLVE_NO_SYMLINKS)`) and caps
  what it reads. Workspace references are relative and validated.
- **I12 — No exfiltration combos.** No task is ever both fs-tainted and net-tainted (sticky,
  from grant issuance, including picker grants and fs-tainted stored tool versions, imports
  always among them). A net-tainted
  task's model context contains no turns from fs-tainted tasks. Data crosses that line only
  through a user-approved cross-task connection (§6, §7) (v1: only a net task's tool into a task that read files; see D31).
- **I13 — No write without undo.** A run with write grants starts only after a snapshot of
  its writable paths has been taken, unless the user accepted "no undo" for that run in a
  trusted prompt. The snapshot's record and the run's authorisation are one transaction, and the
  acceptance is for that run only (a `once` answer, never kept). Implemented in
  `BrokerService._snapshot_for_run` and `_authorise_run` (D28).

**Residual risks accepted for v1** (tracked as issues): image decoding of sandbox-produced
files happens in the shell (mitigated by format allowlist, sniffing and dimension/size
caps); the broker shares the shell's uid; full network grants are coarse; assistant text
can carry injected content across tasks (but never into a net-tainted task from an
fs-tainted one); prompt injection can still mislead the model
within the grants a task already holds (which is why grants are narrow and snapshots exist).
The deny rules (section 7) have documented limits, accepted for v1 (#66): a hard link, placed
inside a granted directory, to a file inside a protected directory is not recognised (only the
same uid can make one, and a sandbox sees none of the protected directories); a bind mount of a
protected directory below a granted one would be exposed by bwrap's recursive bind (making one
needs root, which is out of scope); the run-time re-check of a stored grant compares folded text
only, so it can only refuse more; and case folding is not every file system's own equality.

## 9. Persistence layout

| Data | Location | Readable by sandboxes |
|---|---|---|
| Shell config (TOML), API key file (0600) | `$XDG_CONFIG_HOME/tumbleweed/` | Never |
| Chat history (SQLite), invocation log | `$XDG_DATA_HOME/tumbleweed/shell/` | Never |
| Speech models for `whisper-server` (fetched by `scripts/whisper-model`, hash-checked) | `$XDG_DATA_HOME/tumbleweed/whisper/` | Never |
| Recorded audio | Nowhere: held in memory from the microphone to the request, never written (S06, hands-free S08) | n/a |
| Speech-detection models (Silero VAD, openWakeWord; fetched by `scripts/wake-models`, hash-checked again before every load) | `$XDG_DATA_HOME/tumbleweed/wake/` (named by `models_dir`) | Never |
| Piper and its voice models (installed by the user, named by absolute path in `[voice.tts]`) | Wherever the user put them | Never |
| Synthesised speech | Nowhere: held in memory from Piper's pipe to the player, never written (S07) | n/a |
| Broker data: grants, tasks and the tool store's index (`broker.sqlite3`), tool packages (`tool-blobs/`), audit log (`audit.jsonl`) | `$XDG_DATA_HOME/tumbleweed/broker/` | Never |
| Copy/reflink snapshots (`<SnapshotId>/<n>` and `<n>.meta`; kept 7 days; 100 snapshots and 8 GiB in all, made room for by the new snapshot's own task, never another's, D28) | `$XDG_DATA_HOME/tumbleweed/broker/snapshots/` | Never |
| btrfs snapshots (read-only, `<SnapshotId>-<n>`) | dedicated subvolume on the same filesystem (`SnapshotSettings.btrfs_directory`), on the deny list | Never |
| Snapshot records (task, run, paths with identities, backend, size) | `broker.sqlite3`, table `snapshots` | Never |
| Workspaces (kept 7 days after their task ends) | `$XDG_DATA_HOME/tumbleweed/workspaces/<TaskId>/` | Only their own, at `/workspace` |
| Sockets | `$XDG_RUNTIME_DIR/tumbleweed/` (mode 0700) | Never |

**Sockets.** `$XDG_RUNTIME_DIR/tumbleweed/` is created with mode 0700 and owned by the user. An
existing one that is a symlink, has another owner or has any mode but 0700 is refused, never
repaired; so is a base directory with any group or other permission bit set (0740 included).
On macOS a base or directory with an extended ACL is refused too, since an ACL entry can let
others in whatever the mode says. Where `XDG_RUNTIME_DIR` is
unset, which is the case on macOS, the base is the per-user temporary directory the system
provides (`confstr(_CS_DARWIN_USER_TEMP_DIR)`, `/var/folders/.../T/`: the user's own, 0700,
cleared at reboot); on any other platform an unset variable is an error. Socket names are 1 to
24 characters from `a-z0-9-`, starting with a letter, and the whole path must fit a socket
address (103 bytes). macOS also purges files in that temporary directory that were not accessed
for three days, which a quiet server's socket and lock file are, so a server touches them (and
the directory) every six hours of wall-clock time (the event loop's clock stops while a Mac
sleeps, so it wakes every ten minutes and asks the wall clock); if the socket file or the lock
file is gone or was replaced anyway, the server logs it and closes itself, so that whatever
supervises it starts a new one: two servers must never share a store. A server
holds an exclusive lock on `<name>.sock.lock` while it runs, so the kernel releases it if the
server dies; a socket file found at its path is then removed only if it is a socket owned by the
user, and any other file (a regular file, a directory, a symlink, another user's socket) is left
alone and refused. A second server on a live path is refused and the first is not disturbed.

**Chat history** (`tumbleweed.history`, D16). `$XDG_DATA_HOME/tumbleweed/shell/chat.sqlite3`, with
`chat.locks/` beside it, in directories of mode 0700 (the files 0600), created by the shell.

- *Schema.* Versioned migrations (`PRAGMA user_version`; the file is marked with an
  `application_id`), each atomic, run under `BEGIN IMMEDIATE` so that shells starting together
  migrate once. A file is used only if its schema is exactly what the migrations make (no extra
  trigger, view or column), and never migrated down: a newer version is refused and left alone.
- *Concurrency.* Shells are non-unique, so several may have the file open. WAL mode, a 2 s busy
  timeout (each write that waits longer fails and the chat says so; each write waits at most about
  2 s), every write `BEGIN IMMEDIATE`. **A session has one owner at a
  time.** A shell claims the session it restores or creates with an exclusive `flock` on
  `chat.locks/<SessionId>.lock`, held until it starts another session or exits (the kernel drops it
  if the shell dies). "The last session" is the one with the newest activity (its latest message;
  ties go to the newer `SessionId`) *that is kept* (it has messages, or was made empty by the
  user's "New session": `sessions.user_started`, schema v2) and that no running shell holds, among
  the newest eight such sessions; a second shell therefore gets an older chat, or else an empty one,
  while the first runs. The empty session a shell makes by itself at start is not kept: it is deleted
  when that shell closes or starts another session, and one a killed shell left is deleted by the next
  shell's pruning; so an accidental second shell leaves nothing that could hide the real chat. An
  empty session the user made *is* kept (it restores as an empty chat: "New session", quit, start
  gives an empty chat), but only the newest one: starting another session (in any shell) deletes the empty user-started
  ones that nobody holds. Starting a
  session deletes (in one write) up to 20 sessions with messages beyond the newest 20 of them (empty
  sessions never count towards the cap, so New session cannot push a chat out), and up to 20
  auto-created empty ones, never one a shell holds. Closing a shell whose user-started session is still empty
  (so it is kept) also deletes the other shells' unheld ones. Only the newest 1000 sessions are looked at
  (`SCAN_WINDOW`).
- *What is stored.* Exactly what the transcript shows: message ID, role, text, whether a reply
  completed or failed (and its one-line reason), the `TaskId` (`None` until S19) and the time. A
  reply is saved when it ends, so a crash mid-reply loses that reply and keeps the question. No
  key, configuration, provider metadata or tool result is ever stored (I6); text the user types is
  stored as typed, so a secret the user pastes into the chat is stored like any other message.
- *The file is untrusted input* (the user can edit it, and so can anything that wrote it). The
  chain `tumbleweed/`, `shell/`, `chat.locks/` is opened component by component with
  `O_NOFOLLOW` and examined through each descriptor, and the files relative to them: a symlink,
  another owner, a non-regular file or a second hard link is **refused**; a mode other than
  0700/0600 on something of ours is **repaired** and logged. SQLite opens the file by path itself, resolves any symlink in it then and keeps the resolved
  path (a `/proc/self/fd/<n>` path would only be resolved to the plain one). Straight after it
  connects, and before anything is read or written, the shell reads that path (`PRAGMA
  database_list`) and requires the file and directory there to be the ones it holds descriptors
  for; the directory path and the file in it are compared too. SQLite's own moved-check guards
  writes to the database file, not to the write-ahead log, which holds every message until it is
  checkpointed; so at the end of the open, before any message is saved, `-wal` and `-shm` must
  exist in the directory the shell holds and the resolved path is checked again. These checks
  refuse an accidental redirection (a symlinked or moved directory, a file that is not ours) and
  a swap still in place at a check. They do not stop someone who can rename the directory or its
  ancestors (this user, or root, who can read the history anyway) from swapping in and out
  around the open's reads and sending `-wal`/`-shm` elsewhere; that is outside the threat model
  (`history.files` has the detail, #80 the possible hardening). A file that is not ours is
  checked, read-only, before it is switched to WAL or written to. SQLite runs in defensive mode
  with `ATTACH` off and limits on a value, a statement and an expression's depth; text is read as
  bytes and decoded strictly; every row is validated into a typed record, and a read refuses
  duplicate positions and returns exactly what was measured. A file that cannot be used at all
  (not a database, not ours, a newer schema, unsafe) is **refused**: the shell starts without
  history, says so, and leaves the file as it is. A usable file whose newest session holds
  anything invalid is **not restored**: a fresh session starts, with a notice, and the old data
  is left in place. If a message cannot be saved, the rest of that session is not saved and the
  chat says so; "New session" tries the history again.
- *Restore.* The newest messages of the session, at most 998 (`MAX_MESSAGES` minus room for one
  exchange, so a restored chat can always go on) and at most 4 MiB of text (so that a file of
  maximal valid messages cannot make the window slow to open), become the transcript. "New session" cancels the reply in
  flight, starts a fresh session and empties the transcript, which is also the way out of a full one.
- *The model's context.* The agent keeps no history: each request carries the transcript's finished
  exchanges, and `agent.context` keeps the system prompt, the new message and the newest turns that
  fit a token budget. Tokens are estimated as UTF-8 bytes plus a per-message overhead, an upper
  bound for any text (D16).

## 10. Code layout and layering

```
src/tumbleweed/
  core/       typed IDs, domain primitives, JSON types, errors, config, logging, RFC 8785
              canonical JSON (`jcs`) and the normalised bytes and hash of the tool store (`canonical`),
              and one filesystem helper, `privateparents`: missing parents of a private directory, 0700
  ipc/        framing, typed messages, async client/server
  ui/spec/    UI spec schema, expression AST and value types (no GTK)
  ui/runtime/ state store, expression interpreter, bindings, handler dispatch (no GTK)
  ui/images.py image rules: what may be decoded, the resolver Protocol and its contract (no GTK)
  ui/gtk/     GTK4 adapter that renders specs
  shell/      Adw application, window, chat panel, trusted prompts, terminal pane, canvas host
              (`canvas_tools`: the instances on the canvas)
  shell/viewmodel/  transcript view-model, chat controller, terminal choices and spawner, and the
              trusted prompt's controller (`prompts`) (no GTK)
  agent/      agent loop, tool registry, LLM providers, invocation recorder, prompts, config;
              the `Responder` interface the shell is built against (`agent/responder.py`);
              the canvas tools and the `CanvasHost` protocol (`canvas`), the event snapshot,
              frame and gate (`canvas_events`), the generated spec reference (`spec_prompt`)
  voice/      audio capture, STT, TTS, VAD, wake word
  history/    chat persistence
  broker/     daemon, service, client, policy, grants, paths, tasks, workspaces, store, audit,
              tool store (`toolstore`, `toolblobs`, `toolscli`) and snapshots (later steps)
  tools/      the tool package model, its canonical bytes and hash, bundles, search text (no I/O)
  sandbox/    sandbox policy, bwrap argv builder, seccomp filter, runner, sandbox-exec
```

Layering rules, enforced by import-linter contracts in `pyproject.toml`:

- `tools` never imports `broker`, `ipc`, `agent`, `shell`, `voice`, `ui.gtk` or `gi`: the package
  model is data, used by the broker that stores it and the shell that builds drafts.
- `broker` and `sandbox` never import `agent`, `shell`, `voice`, `ui.gtk` or any LLM SDK.
- `sandbox` never imports `broker`.
- `broker` imports `ipc` only in its daemon layer (`service`, `daemon`, `client`, `shellprompts`,
  `toolscli`); the policy core, storage and audit modules never do, nor do they import the daemon
  layer (`shellprompts`, which asks the shell, does not import `service`, `daemon` or `client`);
  `ipc` never imports `broker`.
- `core`, `ipc`, `ui.spec`, `ui.runtime`, `ui.images`, `agent`, `history`, `broker` and `sandbox`
  never import `gi`; `ui.runtime` and `ui.images` also never import `ui.gtk` or the shell, so they
  cannot reach GTK through them. `voice` imports it only in `voice._gst`, the pin of the GStreamer
  adapter, which only `voice.gstreamer` and `voice.factory` (lazily) import; the rest of `voice`
  cannot import either, and `voice` never imports `shell` or `broker` (the shell depends on it).
  The one edge between `agent` and `voice` is configuration: `agent.config` holds the loader of the
  one file and imports `voice.config` (the `[voice]` model), and `voice.factory` imports
  `agent.config` to read it; a contract lets `agent` import nothing else of `voice`.
- `agent` never imports `shell`; the shell depends on the agent through interfaces. It never
  imports `ui.gtk` either: it reads `ui.spec` and `ui.runtime` (the spec, the runtime's event types)
  and the shell hosts the canvas behind `CanvasHost` (S12).
- `history` never imports `shell` or `agent`; the shell depends on it through `ChatHistory`.
- The Anthropic SDK is imported only by `agent.anthropic_provider`; the rest of the agent, and
  everything else, uses the `LlmProvider` interface (D3). Its HTTP library, `httpx2`, and that
  library's transport, `httpcore2`, are also imported by `voice.whisper`, the speech server's client,
  and `voice.budget` (`httpcore2` only), and by nothing else (D20, #43). `agent` runs its asyncio loop on its own
  worker thread and reaches the GTK main thread only through a dispatcher the shell injects (D11).
- `onnxruntime` is imported only by `voice.onnx`, and `numpy` only by `voice.onnx`, `voice.vad` and
  `voice.wake` (D23): the rest sees the `OnnxModel` protocol, so nothing untyped leaks out of the
  one module that narrows it. `onnxruntime` is imported on the first model load, not at import
  (a test pins it): on macOS it loads frameworks the shell does not need until then.
- `shell.viewmodel` never imports `gi`, directly or through another module, so it cannot import
  the GTK adapter modules of `shell` either. `tests/test_import_contracts.py` plants each
  forbidden import in a copy of the tree and checks that its contract breaks.

## 11. Environments

- **macOS (development)**: shell, renderer, agent and voice run natively (GTK4 via Homebrew,
  PyGObject built into the uv venv). `tumbleweed-shell` finds Homebrew's libraries and data by
  relaunching itself once with `DYLD_FALLBACK_LIBRARY_PATH` and `XDG_DATA_DIRS` extended (D8, README);
  nothing of that runs on Linux. whisper.cpp and Piper run natively (Metal) and are
  reachable over HTTP from a VM. Linux-only parts (bubblewrap, Landlock, seccomp, btrfs) are
  exercised through the Docker harness `scripts/test-linux`. CI runs it as three slices of the
  test files in parallel (`TUMBLEWEED_SHARD`, D36); each slice runs under the same guard.
- **Docker harness**: has the GTK 4, libadwaita and VTE (`gir1.2-vte-3.91`) typelibs, so the
  terminal pane's embedded path runs there and in CI (macOS has no VTE: the fallback path runs
  there). It runs as a non-root user with `--security-opt seccomp=unconfined
  --security-opt apparmor=unconfined --security-opt systempaths=unconfined --device
  /dev/net/tun`, so bubblewrap can create user namespaces and mount a fresh `/proc`, and
  slirp4netns can create its tap device. GTK tests run under weston's headless
  backend with `GSK_RENDERER=cairo`. The image also has a second unprivileged user,
  `tumbleweed-peer`, and one sudo rule that lets the test user run commands as that user and
  as no one else, so that the IPC tests can use a real second uid (S13); it adds no other
  privilege.
- **CI**: GitHub Actions on Linux runs the full suite in the same container image, after
  `sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` on the runner. CI sets
  `TUMBLEWEED_CI=1`, under which any skipped or xfailed `gtk` or `linux` test fails the run
  (an xfail needs an explicit `xfail_allowed_in_ci(reason="#<issue>")`), so the sandbox tests
  can never pass by skipping. The guard exempts exactly one skip: the one the `btrfs` gate
  raises during setup. A loopback btrfs needs root, which CI containers lack, so in CI that
  gate always fires: a `linux` + `btrfs` test never runs in CI, the `btrfs` marker is reserved
  for tests of the btrfs backend, and the backend is instead run in the S27 NixOS VM test, which
  runs the `btrfs`-marked tests as root and drives a write run and its undo through the installed
  broker on a btrfs home. Any other skip of such a test still fails the run. Live tests never run in CI
  either: `TUMBLEWEED_LIVE` is refused when `TUMBLEWEED_CI` is set, and under the guard a
  `live` test may not also be marked `gtk` or `linux`, so none is ever a guarded test. Landlock
  tests are required in CI (Ubuntu kernel); on Docker Desktop's kernel, which has none (#44), they
  skip with the kernel's answer, and so a local `TUMBLEWEED_CI=1 scripts/test-linux` there fails
  exactly those (`TestWithLandlock`): that is the guard working, not a bug. The ABI tests that
  need x86_64 are skipped elsewhere with that reason, so a local `TUMBLEWEED_CI=1` run on Apple
  silicon fails them too. The sandbox tests that are not about Landlock set `require_landlock` by
  whether the kernel has it, so on a dev kernel they run without it and in CI they run with it
  required. The refusal and the "no Landlock" report are tested everywhere, by hiding the
  Landlock syscalls behind a seccomp filter. A macOS job runs the platform-neutral subset.
- **Nix** (S26, D32): `flake.nix` builds the `tumbleweed` package, the sandbox runtime closure and a
  dev shell for Linux on x86_64 and aarch64, with nixpkgs pinned by `flake.lock` and the few
  packages nixpkgs cannot match taken as the wheels `uv.lock` names. The package's wrapper bakes
  in the store path of a manifest of the runtime closure (`TUMBLEWEED_RUNTIME_MANIFEST`), from
  which the broker builds its `RuntimeSpec` (`tumbleweed.broker.nixruntime`): nothing from a home
  directory, a store path only. CI's `nix` job runs `nix flake check` (x86_64 built, aarch64
  evaluated) and the whole suite inside `nix develop`, under the same display and the same
  `TUMBLEWEED_CI` guard as the Linux job, on the runner's own kernel and `/usr`. The package's
  source is an allowlist and `nix flake check` fails if a secret-named file is in it, because the
  Nix store is world-readable (I-secrets: CLAUDE.md).
- **Target** (S27, D33): NixOS (aarch64 and x86_64), `services.tumbleweed` (`nix/module.nix`): the
  broker as the user's systemd service, greetd logging the user into Cage running
  `tumbleweed-shell` (`foot` if it exits non-zero), a Sway fallback session, a VT2 login, PipeWire,
  and a btrfs home that is a subvolume the user owns (snapper timeline; a subvolume for the
  broker's snapshots), as a VM image for UTM/Parallels (`nix/image.nix`). A NixOS VM test
  (`nix/tests/kiosk.nix`, CI job `nixos-vm`) boots it and proves the acceptance list and the
  mechanism behind it (the btrfs backend, the systemd scope, Landlock and seccomp), with a
  test-only peer (`tests/vm/peer.py`) for the shell's side of the prompt.
