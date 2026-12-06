# Decisions

Lightweight ADRs. New decisions are appended; superseded ones are marked, never deleted.

## D1 — Python 3.12+ everywhere, strictly typed (2026-10-15, accepted)

**Context.** The handoff left the language open (Python for iteration speed vs Rust for the
broker). **Decision.** Python ≥ 3.12 for the shell, agent runtime, broker and sandbox
launcher. Typing is strict and extensive: `mypy --strict` must pass, `Any` is banned in our
code, and every entity ID is its own wrapper type (`TaskId`, `ToolId`, …) rather than a bare
`int`/`str`/`UUID`. Domain primitives (canonical paths, workspace-relative paths, byte counts,
versions, model names) get their own types too. See `CLAUDE.md` for the rules.
**Consequences.** Fast iteration and one language for agents to work in. The sandbox's
security rests on bubblewrap, Landlock and seccomp rather than on the broker's
implementation language; the broker sits behind a typed IPC contract, so it can be rewritten
(e.g. in Rust) later without touching its clients.

## D2 — GTK4 + libadwaita, through PyGObject (2026-10-15, accepted)

**Context.** The handoff asked to pick GTK4 or Qt. **Decision.** GTK4 + libadwaita. It is
native to a minimal Wayland/Cage target, and PyGObject also gives us Gio, xdg portals and
GStreamer in one ecosystem. Minimum supported versions: GTK 4.14, libadwaita 1.5 (Ubuntu
24.04 baseline). The asyncio integration uses PyGObject ≥ 3.50 (`gi.events`); if that
proves unreliable, the fallback is an asyncio loop in a worker thread with results marshalled
to the GTK thread via `GLib.idle_add`. `pygobject-stubs` is installed with its GTK4 config.
**Consequences.** GTK needs a display to create widgets, so GTK tests run under a headless
compositor (Wayland headless backend, Xvfb or Broadway) in CI and in the Docker harness.
The renderer's logic is kept GTK-free so most tests need no display.

## D3 — Claude API behind a provider interface (2026-10-15, accepted)

**Context.** Local vs cloud model was open. **Decision.** The agent uses the Claude API
through the official Anthropic SDK, behind an `LlmProvider` protocol. Every model call goes
through one chokepoint that records each invocation (`InvocationId`, session, task, model,
tokens, latency, the provider's opaque request ID). The base URL is configurable so a LiteLLM-style proxy can sit in front later to
proxy and track invocations. Default model: `claude-sonnet-5-5` (latency); configurable per
role. **Consequences.** Needs network access and `ANTHROPIC_API_KEY` for real use; tests
use a scripted fake provider and never need the network.

## D4 — Separate deterministic broker process, typed IPC over Unix sockets (2026-10-15, accepted)

**Decision.** The broker is its own process, contains no LLM code, and is the only component
that creates grants, launches sandboxes, or writes snapshots. Shell and broker talk over a
Unix domain socket using length-prefixed JSON frames whose payloads are pydantic
discriminated unions. Peers must have the same uid (`SO_PEERCRED` / `getpeereid`). Either
side can initiate requests (the broker asks the shell to show permission prompts).
**Why not D-Bus.** A small typed socket protocol is easier to test on macOS and in CI, and to
make strict. A D-Bus facade can be added later if desktop integration needs one.

## D5 — UI as declarative data; code only in sandboxes (2026-10-15, accepted)

**Decision.** The model emits JSON UI specs rendered by a fixed renderer, as the handoff
proposed. Generated code is limited to tool handler modules and one-off data processing,
and runs only in sandboxes. Specs are versioned (`tumbleweed.ui/1`) and validated with
strict limits.

## D6 — v1 scope (2026-10-15, accepted)

**Decision.** v1 = MVP steps 1–4 from the handoff (voice and chat shell; JSON-spec renderer;
sandboxed workspace agents with a root broker; saved, reusable tools), plus snapshots and
undo, network grants, tool composition, and a NixOS kiosk VM image as the target
environment. The VM keeps a fallback Sway session and a VT2 login, per handoff MVP step 5
("remove the regular desktop only once it is no longer being used"). Not in v1:
natural-language file index, local models, host-scoped network egress, removing the
fallback desktop. These are tracked as post-v1 issues.

## D7 — Tasks, and where the sandbox boundary sits (2026-10-15, accepted)

**Context.** The handoff proposes "each workspace agent in a bubblewrap container". The agent
loop needs network access to the LLM API and holds the API key; the risky things it does
are *actions* (running code, reading and writing files), not its own computation, which
never executes model output.
**Decision.** The agent loop runs in the trusted shell process. Confinement is applied to
every action: tool calls are checked by the broker against the current task's grants, and
all generated code runs in bubblewrap. A task (`TaskId`) is the unit of least privilege:
own workspace, own grants, own scope for tool results in the model context. Tasks end on
`start_task`, a new session, or a shell restart, which revokes their task and once grants.
Workspaces are kept 7 days and then deleted.
**Consequences.** One process holds the API key and none of the sandboxes do, so no
sandbox needs network access in order to think. Tasks within a session are isolated by
grants and by excluding earlier tasks' tool results from the context; assistant text still
carries over (accepted residual risk). Running concurrent per-task agent loops (true
multi-agent) is post-v1.

## D8 — The shell finds Homebrew's GTK on macOS by relaunching itself (2026-10-16, accepted)

**Context.** On Apple Silicon `/opt/homebrew/lib` is not on dyld's search path, and the GTK
typelibs name their libraries without a directory, so PyGObject cannot load GTK unless the
Python has that directory in its rpath (a uv-managed Python does not) or
`DYLD_FALLBACK_LIBRARY_PATH` names it. S01 documented exporting the variable in the shell profile
and set it in CI; the `tumbleweed-shell` entry point cannot rely on a profile, and macOS removes
`DYLD_*` from processes started through `/bin/sh` or `/usr/bin/env`, which includes a console script
whose uv-written shebang is `/bin/sh`. A terminal that sets `XDG_DATA_DIRS` without
`/opt/homebrew/share` likewise leaves GTK without its GSettings schemas (Homebrew's GLib defaults
to that directory only while the variable is unset).
**Decision.** On macOS, before importing GTK, the entry point `execve`s the same interpreter with
the same arguments once, with `/opt/homebrew/lib` first on `DYLD_FALLBACK_LIBRARY_PATH` (an unset
variable gets the default `man dyld` documents for older binaries, `/usr/local/lib:/usr/lib`, since
setting it replaces that; nothing derived from `$HOME` or the working directory is ever added) and
`/opt/homebrew/share` appended to `XDG_DATA_DIRS` if that is set. Once GTK is loaded the relaunched
process puts the user's two variables back into `os.environ` (carried through the relaunch by the
marker), so the programs the shell starts, and a `tumbleweed-shell` started from it, see the user's
environment; dyld has read its variable at launch and GLib's directories are pinned first, so
nothing is lost by it.
The prefix is the fixed Apple Silicon one, not read from the environment or from `brew`; a marker
variable prevents a second relaunch; nothing is done on other platforms or when both variables are
already right. Alternatives rejected: exporting the variable in the profile (fragile: lost through
SIP-protected shells), a launcher shell script (a second entry point beside the console script that
`uv run` starts), changing `os.environ` in process
(dyld has already read it), preloading libraries with `ctypes` (tried: with GLib, GObject, Gio and
GTK loaded by absolute path, the typelibs' leaf-name `dlopen` still fails), and documenting a specific
Python build (we do not control the interpreter).
**Consequences.** One extra `exec` on every macOS start (about 15 ms, measured). The relaunched process
no longer inherits the two variables (they are put back), and code that starts subprocesses must
keep passing an explicit, minimal environment (CLAUDE.md) anyway. Linux and the kiosk target are
unaffected.

## D9 — The shell talks to the agent through a callback `Responder` (2026-10-16, accepted)

**Context.** S02 needs an interface for S03 to implement behind a placeholder, ready for replies
that stream, fail halfway and are cancelled. `tumbleweed.agent` may not import `gi`, and S03 chooses
how asyncio meets the GLib loop (D2).
**Decision.** `Responder.start(request, sink) -> ReplyHandle`. The responder reports a reply
through `ReplySink.emit` as a discriminated union of events (`ReplyDelta`, then exactly one of
`ReplyFinished` or `ReplyFailed`), on the thread that called `start`; the handle's `cancel` stops it.
The sink may be called before `start` returns. All models are strict, frozen pydantic classes. The
shell's controller is the sink: it validates and bounds everything the responder says before it
reaches the transcript, and ignores events after a reply has ended.
**Consequences.** No event loop is needed to use or test it, and S03 can drive it from an asyncio
task or a worker thread without changing the shell. New kinds of event (tool calls) extend the union.
Timeouts and per-turn limits stay the responder's job (I9). An `AsyncIterator`-returning interface was
considered and rejected for S02: it would make the shell choose the asyncio integration S03 owns.
Events must arrive on the thread that sent the message; the sink raises `WrongThreadError` from
another one. In the worker-thread fallback of D2 the shell injects a main-thread dispatcher built
on `GLib.idle_add` and the agent calls it; the agent never imports `gi`.

## D10 — Grapheme clusters are found with `regex`'s UAX 29 segmenter (2026-10-16, accepted)

**Context.** Text that passes every size cap can still wreck the shell's layout: one grapheme
cluster of thousands of code points (jamo, a ZWJ chain, a conjunct chain) is one unbreakable glyph
run, and Pango never breaks inside a cluster. The display transform (`tumbleweed.shell.viewmodel.display`)
has to know where clusters are to cap them. Tables of ours for the Extend, SpacingMark, Prepend,
Hangul and Indic conjunct (GB9c) rules were tried first and were wrong in the ways the reviews
found: non-mark Extend characters (U+FF9E, ZWNJ), Hangul syllable sequences, conjunct chains.
**Decision.** Use `regex` (`\X`, upstream's Unicode data) as a real UAX 29 segmenter. It is a new
runtime dependency, and `types-regex` a dev one for `mypy --strict`. It is a C extension with
wheels for every platform the lock covers (macOS arm64, Linux x86_64 and aarch64, Python 3.12 to
3.14), segments 64 KiB in about 6 ms, and the standard library has nothing equivalent. The
transform keeps a cap of its own that does not depend on the segmenter (a break every 256 code
points), so a segmenter that differs from Pango's, or a bug in it, cannot make layout unbounded; it
only makes the cluster cap less exact. The segmenter never sees anything but text, and its pattern
is a constant.
**Consequences.** One more locked dependency to keep current. The transform is exact for new Unicode
versions as soon as `regex` is. Break opportunities stay our own small set (the UAX 14 spaces and
U+200B), because `regex` has no line breaker and an over-inserted U+200B is harmless.

## D11 — The agent runs asyncio on its own worker thread, not on `gi.events` (2026-10-16, accepted)

**Context.** D2 chose asyncio on the GLib main loop (`gi.events`, PyGObject >= 3.50) and named a worker
thread marshalled through `GLib.idle_add` as the fallback. `gi.events` uses an asyncio policy that Python
3.14 deprecates (#47); our tests turn warnings into errors, and the macOS job already deselects the GTK
tests there. It also puts DNS, TLS and the SDK's JSON handling on the thread that draws the window, and
makes `tumbleweed.agent` depend on a GTK-specific event loop. **Decision.** The fallback. `AgentResponder`
runs one asyncio loop on a daemon thread (started on the first reply, stopped when the shell ends),
and reports every `ReplyEvent` through a `MainThreadDispatcher` that the shell injects
(`tumbleweed.shell.dispatch.GlibDispatcher`, a thin wrapper of `GLib.idle_add`); `tumbleweed.agent` never
imports `gi`. The main thread owns all mutable state (the active reply, the conversation); the worker only
posts callbacks. A reply is cancelled by cancelling its task on the worker, and `AgentResponder._deliver` (on the main
thread) drops whatever a cancelled or ended reply posted afterwards; the dispatcher itself drops nothing. **Consequences.** The shell's thread rule (D9, `WrongThreadError`) holds by
construction. Tool handlers, when they arrive, run on the worker thread and must marshal to the UI through
the same dispatcher; none may touch a widget. `PyGObject >= 3.50` stays for other reasons (the Gio and
GStreamer ecosystem), not for `gi.events`. Revisit if #47 is fixed and a single-loop design becomes
attractive; nothing outside `tumbleweed.agent.runtime` and `tumbleweed.shell.dispatch` would change.

## D12 — Provider errors are shown as fixed text; the SDK's logs are silenced (2026-10-16, accepted)

**Context.** A provider, or a proxy in front of it, controls the text of its errors, and an HTTP library's
exception text can name request details. The SDK logs request bodies (prompts) and exception text at DEBUG.
**Decision.** Everything a call can raise is translated, in `tumbleweed.agent.anthropic_provider`, to a
`ProviderError` whose message is ours (the status code and a sentence): the SDK's errors, the HTTP
library's transport errors and timeouts, the SDK's stream-parser errors, and our own validation of what a
server's numbers and JSON say. The chain to the original exception is cut, and a bug anywhere else is
logged by type and place, never by message (`describe_unexpected`). A stream that does not end with
`message_stop` and a stop reason is a failure, and only `end_turn` and `stop_sequence` finish a reply. The invocation log holds only validated, closed or length-capped fields (an `ErrorKind`, never
text). The SDK's, `httpx2`'s and `httpcore2`'s loggers are held at WARNING, so `ANTHROPIC_LOG=debug`
cannot put prompts or a hostile error text in the log. The client follows no redirects (a 307 would resend the key), ignores the environment's proxy variables
(a proxy would see the key, or get it in clear text for a loopback `http` base URL), bounds the size of a
response in the transport (identity encoding only: a compressed response is refused unread, since decoding
happens above the transport; the limit follows the configured token limit), and does not use the SDK's
retries, which sleep for whatever `Retry-After` says: the provider retries a rate limit, an overload or a
dropped connection twice, a capped 10 s apart, only before any of the answer has arrived, and not at all
when `Retry-After` asks for more than the cap (the rate limit is reported at once). Each attempt gets its own
invocation record. A tool call cut off by the token limit does not fail the stream: the stop reason decides. **Not done: refusal fallbacks.** The API can re-run a refused request
on another model server-side (`fallbacks`, a beta header); it is Claude-API-only and would not survive a
proxy `base_url`, so a refusal is shown as "The model declined to answer." Deferred, tracked in #70.
**Consequences.** A user debugging a provider
problem sees the status code and the provider's request ID (in the invocation log), not the provider's
message; the request ID is what support needs. A corporate CA given through `SSL_CERT_FILE` is ignored along
with the other environment settings.

## D13 — The sandbox's limits: `prlimit` between systemd-run and bwrap, and a proof that the scope works (2026-10-16, accepted)

**Context.** S14 needs CPU, memory, pids, file-size and time limits, with cgroup limits where the
host has them and a reported fallback where it does not. Two choices were not obvious: how to set
rlimits for a program that bwrap starts, and when to trust `systemd-run --user --scope`.
**Decision.** (1) rlimits are set by `prlimit(1)` in the command line
(`[systemd-run --user --scope ...] prlimit ... bwrap ... -- command`), not by a `preexec_fn`:
Python between `fork` and `exec` can deadlock a process that has threads, and the broker will have
them; and with `prlimit` after `systemd-run`, an address-space limit never applies to systemd-run
itself. Without `prlimit` nothing runs. (2) The scope is used only if a probe shows it works: the
launcher starts a scope with a memory limit, `TasksMax` and `CPUQuota`, and a constant program in it
reads `memory.max`, `pids.max` and `cpu.max` of its own cgroup. A limit not seen applied is
reported as unenforced in every result, and memory then falls back to `RLIMIT_AS`. A host whose
user manager has no delegated controllers therefore says so instead of pretending. (3) bwrap's
`--json-status-fd` is how a setup failure is told from a program that failed: bwrap writes
`child-pid` as soon as its namespaces exist (before any mount, so it proves nothing) and
`exit-code` only once the program it started has ended, by exit or by signal. A run that ends
without an `exit-code` is a `SandboxLaunchError` carrying bwrap's message.
**Consequences.** The probe costs one scope per runner, and one a minute while the host has none.
The rlimit fallback has no total memory limit, no pids limit (`RLIMIT_NPROC` was measured and
rejected: bwrap's first fork is counted against all of the uid's processes) and no CPU quota
(reported). Unlike the rest, the scope path cannot be run in the container or in CI, where there is
no user manager: its command lines and the probe's decision are unit-tested, the wrapper is
exercised with a stand-in `systemd-run`, and S27's VM test is where the real thing runs (#73).

## D14 — Spec content never creates a surface of its own: dropdowns are lists in place (2026-10-16, accepted)

**Context.** Clipping the canvas contains what is drawn in the window's own surface (I5), and
nothing else: a popover, a dialog, a tooltip and a drag icon are windows of their own, which can
cover the trusted chrome whatever the canvas clips (verified in S02, #53). A spec makes the renderer
build widgets, so each widget that can open one is a way for a spec to reach the chrome. `Gtk.DropDown`
opens a popover; a `Gtk.Entry` and a `Gtk.SpinButton` can open a context menu or an emoji chooser (a
right click, Menu, Shift+F10, a long press, Ctrl+.) and can start a drag of selected text.
**Decision.** The renderer builds no widget that creates a surface. A `dropdown` is a `Gtk.ListBox`
of the enum's options in a scrolled window of bounded height (`ChoiceList`); selecting a row chooses
the option. Text entries and spin buttons are hardened (`tumbleweed.ui.gtk.guard`): the actions that
open a popover are disabled, the long-press gesture is removed, a capture-phase click denies the
secondary button to the text's own gestures, and any other press first drops the selection, since a
drag starts only from a press inside one, and a touch-only click claims every touchscreen
sequence (the selection bubble, handles and magnifier are popups too). No tooltip is set anywhere. Containment was considered
instead (a popover constrained to the canvas) and rejected: GTK offers no way to bound a popover to
a region, so nothing could be proved about it.
**Consequences.** A dropdown takes room in the layout (up to about 180 px, then it scrolls) where a
`Gtk.DropDown` takes one line, which is acceptable for at most 64 options. Selecting text in an
entry and dragging it out is not possible, Shift-click does not extend a selection, and a touch
can focus an entry but not place its cursor or select. The pointer
path (a right click) is covered by the structure of the controllers and by the keyboard and touch
paths' tests, not by a synthesised click, because the headless compositor has no way to inject one.
`tests/ui/gtk/test_no_surfaces.py` enumerates the toplevels and native widgets under the window
after every golden spec and a hostile one, with a control that shows the search is not blind. S18
still closes or blocks non-chrome surfaces while a prompt is pending, as defence in depth.

## D15 — Seccomp refuses how a program gets a unix socket, not `connect`; the launcher is shipped as data (2026-10-17, accepted)

**Context.** S15 must stop `connect()` to a unix socket in a granted directory (#15: a read-only
bind does not), refuse the kernel keyring (#15), apply Landlock from inside the sandbox, and fail
safe where there is no Landlock. Three things were not obvious: how a filter can refuse `connect`
by address family, how code gets into a sandbox that has only the runtime, and how the launcher
tells the broker what it applied.
**Decision.** (1) The filter cannot see the `sockaddr` `connect` points to, so it does not try:
`socket` and `socketpair` take an allowlist of families (inet and inet6 for `socket`, the
network namespace confining them; `AF_UNIX` stream and seqpacket for `socketpair`; `AF_VSOCK`,
`AF_ALG`, `AF_PACKET`, `AF_NETLINK` and the rest are refused with `EAFNOSUPPORT`), which removes
`socket(AF_UNIX)` and datagram `socketpair(AF_UNIX)`. Every `int` argument is compared masked to 32
bits, because the kernel truncates and the register does not: the first round's filter compared
the whole word and `(1 << 32) | AF_UNIX` walked through it to a host listener. A
datagram socket made by `socketpair` can be `connect`ed to a path afterwards (checked, and
tested against a listener in a granted directory), so `socketpair` needed the same treatment as
`socket`; a stream or seqpacket pair is already connected. The alternative, refusing `connect`
altogether, would also end TCP when S22 adds `net.full`. The cost is documented: no unix socket
servers or clients in a sandbox, no netlink (`if_nameindex` fails; read `/proc/net/dev`), and
asyncio's event loop keeps working. (2) The launcher is a
stdlib-only Python script that bwrap writes into the sandbox from a memfd (`--ro-bind-data`) and
that the runtime's interpreter runs (`python3 -I -S`), so it needs no `tumbleweed` on the sandbox's
`PYTHONPATH`, which would be a host mount. The price is that every runtime has a Python
(`RuntimeSpec.interpreter`), which S20's runtime has anyway. A C helper would avoid it and bring a
toolchain into the build; Python was the plan's choice (ABI detection "via ctypes"). (3) The
launcher reports on a pipe it passes as a number and closes at its `exec`, as JSON lines, parsed
with strict models; it writes to stderr, which the program shares, only for a command line it
cannot parse, which only a bug in the runner can produce. It runs with an empty environment and
is given the program's variables as arguments, applied at the `exec`, so that `LD_PRELOAD` in a
policy cannot run code in it before Landlock; the policy refuses loader variables as well. It
reads its environment from `/proc/self/environ`, because Python adds `LC_CTYPE` to its own. (4) The
Landlock ruleset is computed from the policy's mounts by a pure function and given as arguments,
so the mounts and the ruleset are one fact. `require_landlock` is a policy field that defaults to true, and
a missing Landlock is `SandboxUnavailable` before the program starts; false records "unavailable"
in every result. (5) Tests prove each denial against a control run in the namespaces alone, since
the sandbox has no capabilities and many denials would otherwise look the same.
(6) A grant may not be or sit inside `/tmp`: Landlock rights add up down a path, so it would
inherit the write rule of the sandbox's own tmpfs.
**Consequences.** Every sandbox run costs a Python start (about 20 ms). A kernel without Landlock
needs `require_landlock=False`, and the broker decides where that is allowed (D17). The filter
is a deny list; a new dangerous syscall is allowed until it is added, and `DENIED_SYSCALLS` is
where to add it. Landlock's scope covers abstract unix sockets only; pathname sockets rest on
seccomp and the mounts. The 32-bit ARM check cannot be run on Apple silicon or in CI, so it is
proved on the exported program (`tests/sandbox/bpf.py`) rather than on a live AArch32 call.

## D16 — Chat history: SQLite in WAL, one owner per session by `flock`, the model's context taken from the transcript (2026-10-17, accepted)

**Context.** S04 keeps the chat across restarts. Shells are non-unique (S02), so two can have the store open;
the file is the user's to edit, so it is untrusted; the S03 `Conversation` trimmed by message count and bytes
and lived in the agent.
**Decision.** (1) *Store.* SQLite in WAL mode (`$XDG_DATA_HOME/tumbleweed/shell/chat.sqlite3`), typed
repositories over validated records, versioned atomic migrations, and a schema that must equal what the
migrations produce, exactly. (2) *Who owns the last session.* A session has one owner: a shell claims it with an
exclusive `flock` on a file named after it and holds it until it moves on or exits; the last session is the newest
by activity among the kept ones that nobody holds, a kept session being one with messages or one the user
made empty with "New session" (`user_started`, schema v2): "New session", quit, start gives an empty chat; the
empty session a shell makes by itself is deleted when it closes or moves on (or reaped if its shell was
killed), so an accidental second shell cannot hide the real chat; only the newest user-started empty session is
kept (starting one, or closing a shell that keeps one, deletes the others nobody holds, in any shell),
and empty sessions never count towards the cap of 20 chats. Only the newest 1000 sessions are looked at (`SCAN_WINDOW`), so a file of millions of rows costs what a
small one does. (3) *Bad files.* Refuse what is not ours (a symlink, another owner,
not a regular file, a foreign or newer database) and run without history; repair the mode of what is ours;
if the newest session's rows are invalid, do not restore it and start a fresh one, leaving the data in place. Never
delete a file on suspicion. (4) *Context.* The responder keeps no history: the request carries the transcript's
finished exchanges and `agent.context` keeps the system prompt, the new message and the newest turns that fit
at most 120,000 estimated tokens (less when the configuration allows a longer reply: the window minus the reply and a reserve), where a text's tokens are estimated as its UTF-8 bytes plus 16 per message.
**Alternatives rejected.** Sharing a session between shells (two transcripts that cannot see each other's
messages would interleave writes and each model would see half the conversation). A heartbeat column for liveness
(a wall-clock timeout is a guess, and the window between a crash and expiry restores nothing). POSIX byte-range
locks on one file (they belong to the process, so closing any descriptor to the file drops them, and two claims in
one process do not conflict). A tokenizer, or characters divided by four (a new dependency per model; and neither is an upper bound,
which would turn an under-count into a failed reply). A `Conversation` in the agent seeded by the shell (a second
source of truth that "new session" and restore would both have to keep in step). Refusing a file or directory of ours whose mode is too open (that would
lose the user's history over a stray `chmod`, so the mode is set and logged; the API key file is refused instead,
because it is a secret).
**Consequences.** The request carries the chat's `SessionId`, and the invocation log records it, so a model call
can be traced to the conversation it belonged to. **S19 must carry `TaskId` through `TranscriptMessage` and
`ContextTurn`** (messages are stored with it, always `None` today, but the transcript and the requests do not
have it yet), so that task-scoped context and the I12 taint filter can apply to restored history. The estimate overcounts ordinary English by three to four times, so the model sees about 30,000
real tokens of history, not the window's worth; the budget is `history_budget` in `agent.context`: the 200,000-token window less the longest reply the
configuration allows and a reserve, never more than 120,000. A crash in the middle of
a reply loses that reply. A session claimed by a shell that hangs stays claimed until it ends. The oldest sessions
are deleted (20 kept, 1000 messages each). There is no way yet to browse older sessions: S04 restores the last one only. What is deferred is in #80.

## D17 — The broker is layers over one service; a decision is audited in the transaction that records it (2026-10-17, accepted)

**Context.** S17 turns S16's pure decisions into a service: tasks and workspaces, a grant store,
reads and listings, sandbox runs, an audit log. Several choices were open, and several earlier steps
left a duty to it: where `require_landlock=False` is allowed (D15), what to do about hosts that
cannot enforce `pids` and total memory (#74), who owns the sandbox environment (#74), the sandbox's
refusal of grants in `/tmp` (#79), what S16 asked of the daemon (#71), and S13's heartbeat and
per-request deadline (#59, #60, #61). **Decision.** (1) *Layers.* The policy core, the storage
(`audit`, `store`, `workspaces`) and `config`/`compose` know nothing of the transport. `service` is
what a request does, `daemon` the server and `client` the shell's side; only those import
`tumbleweed.ipc`, which imports nothing of the broker, and import-linter keeps it so (a module below
`service` importing `service` would reach `ipc` through it, so a second contract forbids that, and a
test checks the contract names every module). The broker's messages live in
`tumbleweed.ipc.broker_messages` and name IDs and plain text, never broker types. (2) *One
transaction, one audit.* A decision, the consumption of a once grant, the new taint and the audit
entries are one synchronous block: the entries are written just before the database commits, so an
entry that cannot be written rolls the act back and the request is refused, and there is no `await`
between deciding and recording, which makes a lock unnecessary (two requests racing for a once grant
cannot both win). A run has two entries, `sandbox_run` before it starts and `sandbox_run_result`
after, because a crash in between must not leave a run that started unrecorded. If the commit fails
after the entries were written, a `rolled_back` entry follows them. Every refusal once the task is
known is recorded too (a refused run is a `sandbox_run` entry with outcome `refused`), the taint a
new task inherits is read where it is recorded, and what a request reserves (a place under a cap, a
`RunId`) is reserved before its first `await`. (3) *Owners.* A task belongs to the connection that
made it and ends with it; a broker that starts ends what a dead one left (grants revoked, workspaces
kept 7 days, taint kept for the task that replaces it). The daemon, not the caller, owns taint. (4)
*The two host requirements are the daemon's settings, on by default, never a request's.*
`--no-landlock` and `--allow-unenforced-limits` are for a development host (Docker Desktop's kernel
has no Landlock; the container and CI have no systemd user manager); the audit log's start entry
records them, and every result says what was not enforced. Where required, a run on a host whose
runner reports `pids` or total memory as unenforced is refused before anything is opened. (5) *The
sandbox's own paths are deny entries.* `/tmp`, `/workspace`, `/inputs`, the launcher's file and the
runtime's paths are added to the deny list, so a grant the sandbox would refuse is refused when it
is asked for (a prompt is never shown for what cannot run), instead of remapped: a remap would show
the user a different path from the one that is granted. The directory of `$SSH_AUTH_SOCK` joins them
(#71). (6) *The broker owns the environment* of a run: five fixed variables, and a request may add
only `LANG`, `LC_ALL` and `TZ`; any other name is refused, not dropped. (7) *Filesystem calls can be
abandoned.* Anything that walks or opens a path runs on a four-thread pool of its own with a
deadline, because a hung mount blocks a thread for as long as it likes; a late result is discarded
and a descriptor it opened is closed. (8) *The prompt is an interface the broker asks, with
`AutoDeny` until S18.* Its answer is checked against the scopes offered and re-checked by
`issue_grant`; a timeout, an exception and a malformed answer are denials. (9) *Heartbeat, not
deadlines.* `BrokerClient` pings every 30 s and the daemon closes a connection that is silent for 90
s while nothing is in progress (#59). The per-request deadline and cancel frame (#60) and
per-direction unions (#61) are not done here: nothing in S17 needs them (a run ends at its own limit
and the connection ending cancels it), and S18's prompts do. (10) *The store is accepted only after
one read snapshot shows it is exactly ours*, including the automatic index rows of `sqlite_master`,
and is not touched before (not even switched to WAL). **Deviations from the plan.** The broker's IPC
handler timeout is 170 s (the longest run, its setup and 30 s), not the connection default of 25 s.
`read_file`, `list_dir` and `request_grant` take the `RunId` from the caller instead of the broker
allocating one for non-run operations (S16's note): a once grant binds to a run the caller names,
and a caller that names a fresh one gets nothing from a once grant. The wire has no tool binding or
trigger yet, so tool grants are modelled and stored but never apply (S24 adds them). The
start-on-demand connector is in `tumbleweed.broker.client`, not wired into the shell (S19). Reads of
a task's own workspace are not audited (they are not decisions). **Consequences.** Every request
does at least one path walk on a worker and rebuilds the deny rules (about a hundred walks: 15 ms on
a Mac, 8 ms in the container, measured), and the rules must be fresh at each decision (S16). The
audit log is neither fsynced, rotated nor tamper evident (#82). A tree nested more than 128 levels
cannot be deleted by the retention sweep; it is reported and retried after a pause that doubles with
each failure, so that it does not hold up the rest (#84). S18 must extend the prompt interface (a
`PromptId`, the picker, the requesting tool) and the wire for broker-to-shell requests.

## D18 — The terminal escape hatch: the passwd shell, an environment made with `env -i`, a shortcut that is not a GAction (2026-10-17, accepted)

**Context.** S05 gives the user a terminal that works when the agent is broken. It is also the
one place in the shell where a process the user controls is started, so what it runs, with what, and who
can ask for it matter (I1, I6). Four things were not obvious.
**Decision.** (1) *Which shell.* The passwd entry (`pwd.getpwuid(os.getuid())`), not `$SHELL`: `$SHELL`
is set by whatever started the shell (a launcher, a parent a user did not write), and the passwd entry
is what `login(1)` and `chsh(1)` use. A shell that is not an absolute path to an executable regular
file (or has an `=` in the path, which `env` would read as an assignment) falls back to `/bin/sh`, logged;
a uid with no passwd entry gets `/bin/sh` in `/`. The working directory is the passwd home if it is a
directory, `/` otherwise. It is not a `CanonicalPath`: no decision about access is made from it and
nothing is opened through it by the shell (I11 is about workspaces).
(2) *The environment, and `env -i`.* VTE's `spawn_async` documents `envv` as "variables to add"; it adds them to a copy
of the *parent's* environment (measured: the first test run saw `GSK_RENDERER`, `UV` and
`PYTEST_CURRENT_TEST` in a shell that had been given a short list). So an explicit list cannot be
passed to VTE. The argv is `/usr/bin/env -i NAME=value ... shell -l`, which clears what VTE added and
sets exactly ours, with no Python between `fork` and `exec` (a `child_setup` callback would run
Python in the forked child of a process with threads: D13 rejected the same for `preexec_fn`). The
list is `PATH`, `LANG`, `LANGUAGE`, `TZ`, `LC_*`, the session (`DISPLAY`, `WAYLAND_DISPLAY`,
`XDG_*`, `DBUS_SESSION_BUS_ADDRESS`, `XAUTHORITY`, `SSH_AUTH_SOCK`: the user's own terminal should reach the
user's own session and agent) and what the passwd entry gives (`HOME`, `SHELL`, `USER`, `LOGNAME`), plus `TERM` and
`COLORTERM`; `SECRET_ENV_VARIABLES` are removed even if the list were extended, and a value that is not plain
printable text of at most 4096 characters is dropped. The external terminals get the same
environment through `subprocess`, which does not merge.
(3) *The external terminal.* Chosen from a constant: `/usr/bin/open -b com.apple.Terminal <home>` on macOS (by bundle identifier: `-a` picks by display name) (the only
way to open a window in a directory without Apple events), elsewhere the first of `x-terminal-emulator`,
`gnome-terminal`, `kgx`, `konsole`, `xfce4-terminal`, `alacritty`, `kitty`, `foot`, `xterm` that is
executable on the *absolute* entries of `PATH` (an empty or relative entry would search the current
directory). `PATH` is the user's own, trusted as far as the shell they type into is. No configuration, no
`$TERMINAL`, no `$TERM_PROGRAM`: a file or a variable that names the program is a command line to
trust. The program gets no arguments and the home directory as its working directory, which each of
them gives the shell it starts, so no per-terminal flag table (and no text in any argv but the home
directory on macOS, passed as one argument). It runs in a session of its own and is ended with the
shell: those still running as its children are signalled together (a bounded SIGTERM, then SIGKILL, one
shared deadline), at most eight at a time. Not Terminal.app on a Mac (`open` returns at once), nor terminals
that hand the window to a server (gnome-terminal).
(4) *Shortcut, not GAction.* The window's and the application's actions are exported on the session bus
(#54, `test_session_bus.py`), so any process of the user could activate one. Showing a pane is harmless, but
this one **starts a process**, and "no way for anyone else to start a shell in the user's UI" is a
property worth the one line of code: F12 is a `Gtk.Shortcut` in the capture phase (VTE would take
the key if it came later, and the pane could never be closed from the keyboard) and the button a plain
widget, as the Esc key and the "New session" button already are. The pinned set is unchanged, and
`tests/shell/test_terminal_pane.py` checks that no action of the window or application mentions the
terminal. F12 because it is the key of the drop-down terminals (Guake, Yakuake), no application the
shell shows uses it, and a Ctrl chord would take one from the shell itself; and Ctrl+L, which *is* a
chord the shell uses (clear screen), is a GAction that is disabled while the terminal has the focus, so
that GTK lets the key through to it.
**Not done.** Ctrl+Q (quit the shell) and F9 (the side panel) still take their keys while the terminal has the
focus (#90). A configurable external terminal, and a check of the list against real terminals, are #91.
A second terminal pane, tabs, copy and paste buttons and a configurable key are not in v1.
**Consequences.** `Vte` is imported only by `tumbleweed.shell.terminal_pane` and its loader, and a test
holds the line (`tests/shell/test_terminal_isolation.py`). That test is a tripwire against accidental or
casual use, not a security boundary: a static check of Python cannot stop deliberate obfuscation (`exec`
of a computed string, `ctypes`, a C extension, a monkeypatch from another module), which is what code
review and the import contracts are for. I1 holds because no code of ours types into the terminal or
reads it. In the two Vte modules the test allows only the attribute names they use today (private
single-underscore names apart), pins the imports to the exact (module, name) pairs with no `as`, allows
only the constant signal `child-exited`, no dunder but `__init__` and `__name__`, no call of an unknown
bare name, none of `getattr`, `setattr`, `vars`, `eval`, `exec`, `compile`, `globals`, `locals`,
`__import__`, `attrgetter`, `methodcaller`, no class derived from Vte and no `do_*` override, and no key
controller (`EventControllerKey`, `EventControllerLegacy`), which it also rejects in `window.py`. In the
rest of `src/` it is a denylist by name of the calls that feed or paste, read text, match or search the
screen or reach the pty, of any `.props` access, of the properties and signals that carry what the shell
says or what is typed, of `emit` of those and of the clipboard signals, and of subclassing `Vte.*`.
Gaps: outside the Vte modules an alias, `getattr` or a variable signal or property name; a key
controller made elsewhere (S06's push-to-talk is one, reviewed and pinned by test: it does nothing
while the terminal has the focus, D20); methods Vte adds later (outside those modules); a widget handed to another
module; deliberate obfuscation.
Closing the terminal moves the focus to the chat input. That shows the side panel again if F9 hid
it, because the input must be visible to take the focus; it applies whether the shell exits or F12
closes the pane, and it is deliberate: closing the terminal is a return to the chat.
The stubs have two gaps, both in that one module:
`spawn_async` lacks the `child_setup_data` argument, and `os.waitid` is missing from the macOS stubs. A shell closed
with the window is signalled and its exit is *seen* (`waitid` with `WNOWAIT`), not reaped by us, so that
we never reap behind VTE's GLib child watch (which would make GLib warn about `ECHILD`); when the main loop is
ending, init reaps it. The image gets `gir1.2-vte-3.91`.

## D19 — The tool store: one canonical package, an index in the broker's database, blobs named by their hash (2026-10-18, accepted)

**Context.** S23 gives the broker durable, versioned tool packages (ARCHITECTURE section 5). The
plan fixed the shape (manifest, UI spec, code, RFC 8785 plus NFC and LF, a content hash, SQLite
and a content-addressed blob store, immutable versions, FTS5, bundles, IPC and a CLI); it left open
where the package model lives, what the hash covers, how an import may touch an existing tool, how
the CLI reaches the store, what is audited, and what #62 (iterative `jcs`) and #23 (int against
float) ask. **Decision.** (1) *The package is pure and lives in `tumbleweed.tools`*, not in the
broker: the shell builds drafts in S24 and needs the model, and a model that imports no broker, no
transport and no GTK can be tested and bounded on its own (an import contract keeps it so). The
normalised bytes and the hash are in `core.canonical` on top of `core.jcs`, the one canonicaliser;
`ui.spec.text.canonical_text` now calls the same normaliser. (2) *The hash covers the whole
package*, not only the code: manifest, spec, modules and taint. A tool grant binds to the hash, so a
change of what a tool declares, or of what it may embed, needs a new grant. The taint is inside the
package for the same reason: it cannot be edited out of a stored version without breaking the hash.
(3) *Normalise, then validate.* Every string and key is normalised before the bytes are made, and the
normalised package is parsed by the strict models; NFC can lengthen a text, so a draft that is valid
as written and not as stored is refused. A draft from outside (`parse_draft`) is normalised before it
is validated, so it is judged by the length it is stored with. Text with a code point Unicode 15.0
had not assigned is refused (`core.unicode15`): NFC changes between Unicode versions (U+105D2
U+0307 composes in 16.0), so Python 3.12 and 3.14 would otherwise hash one text two ways. A bundle must *already* be in normal form and is
refused, not repaired, when it is not: otherwise the hash it states would not be the hash stored; and
the file is exactly canonical JSON, so that the bytes hashed are the bytes in the file.
(4) *No archive.* A bundle is one canonical JSON document around the package's own bytes, so there
is no member, path or expansion to attack; it is parsed by the same closed models as a stored
package, which is how nothing but the declared fields (no grant, no state) can travel (I8). (5)
*The index is in `broker.sqlite3`, the packages are files.* One database means one hardened open,
one exact-signature check (the FTS5 shadow tables included) and one transaction for a change and
its audit entry; a separate file would have duplicated all three. Packages are files named by their
hash in `tool-blobs/`, opened through a directory descriptor with `O_NOFOLLOW`, verified on every
read and never replaced (written to a temporary name and linked, which cannot overwrite); the index
keeps copies of name, description, tags, taint and size for listing and search, and `open` refuses a
package that disagrees with them, so editing either one is detected. (6) *Versions are immutable
by having no operation that changes them,* and by a primary key, a unique hash and a link that
fails if the name exists. A refinement is a save of a tool that exists: the version is the newest
plus one, assigned where it is stored. (7) *An import never touches a lineage it does not own.* It adds a tool whose ID the store
does not have; the same version byte for byte changes nothing; any other bundle for a known ID is
a `conflict`. A bundle that could be the "next version" of a tool the user has would show a stranger's
code in the place of the user's, and the alternative (renaming the ID) changes the hash the bundle
states. Updating from a bundle is a flow of S24. (8) *An import is `fs`-tainted whatever it claims.* The first version of this decision kept a
bundle's claimed taint, on the premise that a bundle holds none of this user's data; that was
false, because a bundle is file input that a task which could read files and write one may have
made, with their content in it, claiming none (I12). The index now keeps two fields: `taint`, what
open and grant decisions must read (S24), is the claim plus `fs` for an import and the task's own
for a save; `claimed_taint` is the package's own, for display. The package is not rewritten, so
its hash is the bundle's and export and import are hash-stable (the alternative, rewriting the
taint and recomputing the hash, would make a re-export a different tool). The origin is the
index's to say, because a package cannot record how it came without changing its hash; editing the
database is out of scope (section 8). Lowering an import's taint is a user's decision in a trusted
prompt (S18, S24; #98). A refinement never cleans a lineage either: the newest version is the one
that is opened, so a refined version's taint is its task's plus the effective taint of the version it
refines, and a save that would make that both is refused. (9) *Saving takes the taint from the task, inside the block that stores it.*
`BrokerService.save_tool` reads the broker's record of the task and stores the version in one synchronous section with its
audit entry, so a grant that arrived a moment ago is in it (I12). It has no IPC request: the model's
`save_tool` is S24's. (10) *Audit:* a saved or imported version, an export and a refused import
have entries, written before the act in its transaction; listing, showing and searching do not (they
are reads of the broker's own store), and importing a version the store already has changes
nothing and has none. An export is audited because a bundle is content that leaves the broker's
custody. (11) *The CLI is a client of the broker.* `tumbleweed-tools` talks to the running broker
over IPC and opens no store: one writer, one audit log, one place for the checks. It does not start a
broker, and its only waits are bounded. (12) *Search is words.* The text a user or model types is
reduced to at most eight quoted prefix terms before FTS5 sees it, so no syntax (and no syntax error
or costly form) is reachable; the number of tools is bounded, so is the cost of a query. (13) *Limits:*
400 KiB a package, 256 KiB its spec, 16 modules of 48 KiB (96 KiB in all), 500 tools, 100 versions of
one, 256 MiB in all; the biggest package and its bundle fit one IPC frame with room to spare.
(14) *Version numbers* stop at 2**53 (the largest integer a JSON double holds exactly), so a version
survives canonicalisation; a tool at the last one cannot be refined, and says so.
(15) *#62 and #23.* `jcs.canonicalize` walks iteratively with a budget of values and bytes (a
hostile value costs a bounded amount and cannot reach the recursion limit), and only validated
values are canonicalised here. Inside a `json` value an int and a float of one value are one value
once canonicalised; the bytes and the hash are stable, and consumers must not depend on the
difference (stated in `jcs`, `canonical` and ARCHITECTURE section 5). **Deviations from the plan.**
No archive format; list and search are one request (`list_tools` with a query); `save` exists in the
service and the store but has no IPC request or model tool (S24). **Consequences.** A tool is as big
as its package: 400 KiB at most, and the broker canonicalises a few times per import
(about 10 ms for the largest, on the event loop: #96). A stored version can never be corrected, only superseded. An import of a newer
version of a tool the user has needs S24's flow (#95). Blobs are never garbage-collected, and nothing
removes a tool (an orphan from a failed transaction stays and the next save of the same bytes finds
it): #94, with the audit log's rotation (#82). A module named like a
standard library module is a valid name; the sandbox loader keeps it from shadowing (#56).

## D20 — Speech input: whisper-server over `httpx2`, a push-to-talk controller with two worker threads, GStreamer confined to one adapter (2026-10-18, accepted)

**Context.** S06 adds push-to-talk dictation. whisper.cpp runs natively (Metal) and the shell reaches it
over HTTP; the Anthropic SDK already brought `httpx2` (#43), so a second HTTP stack had to be justified.
Capture needs GStreamer, which a Mac does not have by default and which the stubs type loosely. The
transcript is text from a server, derived from whatever the microphone heard.
**Decision.** (1) *HTTP: `httpx2`,* the library the SDK uses and `agent.anthropic_provider` already
declares, in its synchronous client, because the call runs on a worker thread. The alternative, the
standard library's `http.client`, would have added no dependency but needs multipart framing, timeouts and
size limits written by hand; one stack with a tested configuration was preferred. The import contract
allows `httpx2` in `voice.whisper` only, and `httpcore2` (httpx2's own transport library, now a declared
dependency, already locked) in `voice.whisper` and `voice.budget`; `Closes #43`. (2) *Bounds in the client:* the answer is read with `iter_raw`
(before any decoding) and counted, `Accept-Encoding: identity` is asked for and any content encoding is
refused, redirects and environment proxies are off, **one deadline bounds the whole exchange**:
httpx2's timeouts are per operation and each byte that arrives starts a new one (a server sending
its status line a byte at a time held the worker for minutes), so the speech client's transport runs
on `voice.budget.BudgetBackend`, a network backend that cuts every operation (lookup, connect, TLS,
write, read) to what is left of `request_timeout`; only the OS resolver, once asked, cannot be
shortened (the request stops waiting). An `AbortSignal` per utterance, set by `cancel`, shuts the
request's sockets down, so Esc does not leave the next transcription queued behind it. Status, type and
a strict pydantic model of the one field read are checked
(`extra="ignore"` on purpose: a newer server may add a field). (3) *Threads:* `VoiceInput` lives on the
main thread and does no I/O; an audio worker opens, stops and cancels the capture, a speech worker makes
the request, both daemon threads, results posted back with the utterance's generation so that an
abandoned utterance is dropped. Two workers, so that a slow server never delays the next *recording*; `cancel` aborts the request in flight so that it does not delay the next transcription either.
(4) *GStreamer is optional and confined:* `voice._gst` pins `gi`, `voice.gstreamer` builds the pipeline
from fixed element names (never `parse_launch`, never a user string), and `voice.factory` imports it
lazily, so a host without it starts the shell and says so on the first press; the Linux image installs the
typelibs and the base plugins only, and the adapter is tested with `audiotestsrc`. It is written against the
raw GI API, not gst-python's overrides, which not every install has. Stop sends EOS and waits a bounded
time before tearing the pipeline down. (5) *The transcript is the user's words.* It is cleaned in one
function (`stt.clean_transcript`) and then enters the input as typing would, not framed as untrusted data
to the model: it is what the user said, with the authority of typing. The real defences are that the
microphone is open only while the user holds the key (or has toggled the button), that nothing
voice-derived can answer a prompt (I10), and that the text is shown as plain text (I4). A draft already in
the input is never sent by a transcript, and over plain http to an address that is not local
(where the network could rewrite the transcript) no transcript is ever sent automatically:
`edit_before_send` is forced on. (6) *Audio is never persisted:* no voice module can write a file (an AST scan), the pipeline is
built from fixed elements none of which writes, a Python audit hook sees no write during a whole
utterance (it cannot see native writes, so a Linux test runs a real capture and checks that no file
appears). (7) *Push-to-talk is a key and a button,
not `GAction`s,* which the session bus would export. The key is Ctrl+Space, fixed (#100); the button
toggles. The key is a capture controller on the window, so it is the reviewed exception to S05's
rule that the terminal's keystrokes are nobody's (D18): in the terminal pane it returns False and
keeps no state (Ctrl+Space is the shell's: set-mark), and a test pins what its handlers read; the one other key it takes is a plain Esc while an
utterance is in progress (the terminal would otherwise get the bubble-phase Esc), and the Mic button
takes no focus, like the Terminal button. It is
latched, so key repeat records nothing more and a space typed during a click-started recording does
not end it. (8) *The indicator gains `TRANSCRIBING`* (S08's state machine names it); `THINKING` and `SPEAKING`
stay for S07. (9) *Config:* a `[voice]` table beside `[agent]`, read apart from it (a mistake in one does not
disable the other; a syntax error in the file is both's), the URL validated by `SttEndpoint` when the
file is read; `TUMBLEWEED_STT_URL` overrides it. (10) *Models* are fetched by `scripts/whisper-model`
against pinned SHA-256 hashes, and Homebrew's `whisper.cpp` formula builds without the server, so the
README builds it from the tagged source (checked against v1.9.5 with Metal).
**Deviations from the plan.** None in scope. The plan says "(listening -> transcribing)" and the S02
indicator had no such state, so one was added.
**Consequences.** A request takes at most its timeout (the OS resolver aside). A hung audio device
leaves the audio worker stuck, since GStreamer's state change to NULL has no timeout: the indicator
says "transcribing", or "idle" after Esc while the device may still be open, until the device returns
(#101, deferred: the fix is a disposable thread with a bounded join and a visible "device busy" state);
the main thread stays free. `agent.config` imports `voice.config`, and `voice.factory` imports `agent.config` (the loader)
and `agent.errors`, nothing more between the packages (two contracts). The macOS and PipeWire/Pulse capture paths are not exercised in CI (no device, and no
GStreamer on the macOS runner); the pipeline up to the source is (#102). Whisper can invent words from
silence; only a tap under 300 ms and a bare annotation are dropped until S08's VAD (#103).

## D21 — Rich widgets: an image is inspected before it is decoded, off the main thread, by a pinned loader; a text view shows the text as it is (2026-10-18, accepted)

**Context.** S11 gives the renderer the widgets real tools need (image, table, text view, tabs,
expander). Each one takes untrusted data into a native library or a layout: an image is a hostile
file from a sandbox (I11) that a C decoder parses in the shell's process, a table can bring 20,000
cells, a text view long text, and every one of them runs on the thread that also serves the trusted
chrome (I9). **Decision.** (1) *Images are resolved, inspected, then decoded, in that order*
(`tumbleweed.ui.images`, `tumbleweed.ui.gtk.imageview`). The `ImageResolver` protocol (`read(ref,
limit) -> bytes`) is the only way to a file; the renderer never opens a path, and a renderer given
none refuses every image. The contract is written in the module and tested by
`tests/ui/image_contract.py`, which every implementation passes: it opens the ref component by
component without following links, never leaves the workspace, returns at most the limit, and treats
the ref as a literal name, so `-rf.png`, `~root/x.png` and `%2e%2e/x.png` are a file and two
directories called that (the tests put a trap on each: a home directory with an `x.png`, a file next
to the workspace). In S11 the resolver is a fake (`FakeResolver`, in memory) and a reference opener
over a real directory (`DirfdResolver`, in the tests), both passing the contract; S19's
broker-backed resolver adds its own subclass of `ResolverContract`. (2) *Inspection reads the bytes,
not the name.* `inspect_image` recognises PNG, JPEG and WebP by their magic numbers and reads the
size from the header (PNG's IHDR, the first frame header of a JPEG found by walking its segments by
their lengths, a WebP's VP8, VP8L or VP8X chunk), by hand, with no library: an SVG named `x.png`
starts with `<`, and is refused as not an image. An animated WebP is refused (its frames are as many
decodes). The caps are 8 MiB for the file, 8,192 pixels a side and 16,777,216 pixels (64 MiB of
RGBA, `MAX_DECODED_BYTES`); they are renderer constants, set so that the largest image costs a
decode of a second or so on a worker, and a decode's working memory is a small multiple of its
decoded size, which is at most 64 MiB of pixels (a progressive JPEG of that size peaked at about 145
MiB, and scaling while loading, below, does not lower the decoder's peak), two at a time. The caps
are checked before the decoder is made. A JPEG of more than 64 scans (`MAX_JPEG_SCANS`) is refused:
each scan is another pass of the decoder over the whole image, so a file that repeats one thousands
of times would decode for minutes to hours (2,000 repeats took 44 s) on a worker that cannot be
interrupted; with the cap the worst case is a few seconds. The count is of the bytes `FF DA`
anywhere in the file, so it can over-count inside metadata (an EXIF thumbnail has scans of its own):
it fails closed, never open, because a scan marker in the entropy-coded data is always escaped. A
WebP is walked chunk by chunk and refused if it has an ANIM or ANMF chunk, whatever its header flag
says. (3) *The decoder is pinned.* gdk-pixbuf, asked to load bytes, sniffs them and picks any
installed loader, SVG's included; `Gdk.Texture.new_from_bytes` sniffs the same way (and falls back
to gdk-pixbuf). `PixbufDecoder` instead makes the loader for the one format that was inspected
(`PixbufLoader.new_with_type`), so a PNG loader given SVG text refuses it
(`test_a_loader_is_made_for_the_format_that_was_inspected_and_never_sniffs` makes `inspect_image`
lie to prove it, and shows that a sniffing loader would have decoded the same bytes). The loader's
`size-prepared` signal, which comes before it allocates pixels, is checked against the header's size
(a loader told to make 1 by 1 if they differ), and the pixbuf is checked again after. An image over
480 pixels a side is scaled to that size as it is loaded (`fit`; one at or under it is kept exactly
as it is), so what a view keeps is at most 480 by 480 by 4 bytes, and a tool's views together hold
at most 64 MiB of pixels (`PixelBudget`, reserved on the worker before the decode and given back
when the view clears, is replaced or is closed; over it the image says it is too large, and is not
tried again until its ref changes). 20 views of one 8,192 by 2,048 PNG used to keep 900 MiB. WebP
needs gdk-pixbuf's WebP loader (`webp-pixbuf-loader`, which the test image installs); a system
without it shows the line for an unsupported format. The libraries behind the loaders still parse
hostile bytes in the shell's process: that is the accepted residual risk of ARCHITECTURE section 8,
and decoding in the sandbox is #33. (4) *Nothing slow runs on the main thread.* The read, the
inspection and the decode run on two daemon worker threads shared by every image in the process; the
result (a `Gdk.Texture`, or an `ImageError` that carries the fixed line to show) comes back with
`GLib.idle_add`. A widget has one job in flight and wants one ref: a newer ref replaces the one
waiting, a result for a ref no longer wanted is dropped, a closed tool ignores what arrives. A
resolver that never returns holds a worker, not the interface (its contract says it bounds its
wait); a decode cannot be cancelled, only bounded by (2). (5) *A table is a `Gtk.ColumnView` of
plain-text labels, built from strings made when the value arrives.* At most 1,000 rows, cells of at
most 256 characters on one line, names of 64; all of it claimed from the tool's text budget
(`TextBudget.room`), so the rows that do not fit are left out with a line saying so and are added
when room appears. There is one factory per possible column (32), made once, so every signal handler
is the tool's guarded one and is undone on close. Not selectable, columns not draggable (a drag has
an icon), no header menu. Sorting was left out: it needs a comparison per type and a Python callback
in GTK's sorter for a feature the spec does not ask for. (6) *A text view takes the text as it is.*
A label needs the display transform, which inserts U+200B to make long runs wrap and has to take
them out again when text is copied (#63). A `Gtk.TextView` wraps at any character and lays out line
by line (8,192 characters of one run, of CJK or of one grapheme cluster measured in a few hundredths
of a second), so nothing is inserted and a selection, the primary selection included, is the source
text. Bounds as for an entry: 8,192 shown characters, the budget, read-only when cut, typing and
pasting held to the cap (`insert-text` is stopped, so a megabyte paste changes nothing). #63's
remaining part, a transcript that reuses this, is not done here: it is S04's code; #107 records that
a read-only `Gtk.TextView` is the way. (7) *Tabs are a `Gtk.Notebook`, an expander a
`Gtk.Expander`*, titles plain, ellipsized lines claimed from the budget; the notebook's tab menu is
off. (8) *No surface:* `harden_text_view` gives a text view what `harden_text` gave entries (D14);
the column view and notebook have no popover to turn off, and `tests/ui/gtk/test_no_surfaces.py`
renders a hostile spec that has all of these, with a real image decoded, every tab visited and every
view typed in, and finds none. **Consequences.** S11 adds `PixelCount` to `core.types`, an import
contract for `ui.images` (no `gi`, `ui.gtk` or shell), `images=` on `RenderedTool` and
`CanvasView.show_spec`, and `gir1.2-gdkpixbuf-2.0` and `webp-pixbuf-loader` to the Linux image. An
image appears a moment after its ref is set (`Loading the image...` meanwhile), and putting the
widgets back to the state after a failed handler does not read a shown image again (an equal ref
assigned is read again). A table is the first 1,000 rows however the budget stands; a cell is a line
of at most 256 characters. A text view is a fixed 160 pixels tall and scrolls. A text view's text
cannot be edited while it is cut or the budget has no room for it, like an entry. The default
`RenderedTool` has no resolver, so `tumbleweed-render` shows every image as unavailable until S19.
**Deviations from the plan.** None; the resolver is a fake in the renderer's tests, as the plan
says, and the real one is S19's. What was left out is in #109 (WebP loader packaging for S26, table
sorting, content-sized views, a workspace for `tumbleweed-render`, uncancellable decodes) and #107
(the transcript, #63).

## D22 — Speech output: Piper as one process per sentence, text on stdin, barge-in by generation and abort signal, GStreamer playback in the one adapter (2026-10-18, accepted)

**Context.** S07 reads the assistant's replies aloud, starting with the first sentence while the rest
streams, and lets the user interrupt. What is spoken is model output (untrusted text); what speaks
it is a program and a library that touch the audio hardware. (D21 is reserved for S11.)
**Decision.** (1) *Piper, as a subprocess, one per sentence,* not HTTP: the plan allowed either; a
child is the smallest thing that works and is killed in one call (`killpg`) when the user
interrupts. The cost is that Piper loads the voice for every sentence (#112 is the long-lived
alternative). The argv is `[piper, --model, <voice>, --output_raw]` from two configured absolute
paths (`[voice.tts]`); the program is resolved through symlinks (Homebrew's links), the voice model
must be a regular file at an **already canonical** path (a symlink, a dot or a symlinked directory is
refused, not followed) and is looked at again before every start. The check and Piper's own open are
two steps; a local user who can swap the file in between is outside the threat model (it is the
user's file). The text goes on **stdin**, one clean line of at most 1000 characters, never on the
command line; the environment is a fixed three variables (`PATH`, `LANG`, `LC_ALL`), none of ours, so
`ANTHROPIC_*` and the broker's and shell's settings cannot reach it (I6); no shell, no inherited
descriptors, a session and a process group of its own, `/` as its directory. Audio is capped in bytes as
it arrives, stderr is drained and kept to 2 KiB (killed past 1 MiB), one deadline bounds the sentence
(default 20 s, at most 120), every wait is a 50 ms `select` that looks at the abort signal, and the
process is always reaped (no zombie), signalling only while it has not been reaped, under one lock,
so a freed pid is never signalled. The voice package's file-writing scan keeps its meaning: `piper`
is the one module allowed to import `os` (file type, `killpg`, the child's pipes), and a test pins
which `os` functions it uses. (2) *One chunker strips and cuts* (`voice.speakable`): fenced code blocks
are dropped, block marks (heading, bullet, quote) and inline marks are removed, links keep their text
and lose their address, bare addresses become "link", and the words of an inline code span are kept
(they are part of the sentence; a sentence with a hole in it is worse). Text is made safe in the same
pass (controls to spaces, format characters, surrogates and unassigned code points dropped,
whitespace collapsed to one line), sentences end at `.`, `!`, `?` or a line end, a run with no boundary
is cut at 400 characters, a sentence under 12 characters waits for the next so Piper is not started for
"Sure." alone, and the block-level state is bounded (a few characters, and a run of fence marks held as a character and an
exact count, with no cap: a fence closes only on a run at least as long as its opener), so memory is
bounded. The reply speaks at
most `max_reply_chars` (default 4000); the user is told once that the rest is dropped. (3) *Two workers,
a generation and an abort signal per reply* (`voice.output.SpeechOutput`, the same shape as
`VoiceInput`): the synthesis worker and the playback worker run in order, so sentence N+1 is made
while N plays. `stop` bumps the generation, sets the reply's `AbortSignal` (which kills Piper and
mutes the player *from the calling thread*, without waiting) and forgets the reply: later text of it is
dropped, queued sentences are dropped by the worker, a chunk that finishes late is dropped before the
player, so nothing of a stopped reply starts afterwards (tests use a synthesiser that ignores the abort,
and a player queue, to prove each check). A worker's failure sets the signal itself, so the sentences
queued behind it are dropped before the main thread has heard of it. (4) *Playback is GStreamer, in
the same adapter as capture* (`voice.gstreamer`, behind `_gst`): `appsrc ! audioconvert !
audioresample ! volume ! <sink>` from fixed names, `osxaudiosink` on macOS and `pipewiresink`,
`pulsesink`, `autoaudiosink` on Linux, a new pipeline per sentence; `PlaybackSink.TEST_NULL` is a
`fakesink` in real time for the Linux tests. `play` polls the bus every 20 ms for EOS and the abort
signal, and the abort mutes the `volume` element at once. The image needs nothing more (the base
plugins have all of it). (5) *The assistant does not hear itself, by ordering.* `BargeIn` (a
`VoiceObserver`) stops speech when `VoiceInput` enters LISTENING, which `press` does before the audio
worker is asked to open the microphone, and nothing is spoken while it is open (`set_microphone_open`).
Echo through speakers is not cancelled (#117, for S08). (6) *Keys:* no new controller. The one
reviewed push-to-talk controller's Esc now also takes "a reply is being spoken" (it reads the speech
phase, never the event, and the pinned handler names gain `speech`), **except while the terminal has
the focus**: how long speaking lasts is the model's doing, and a user in vim must not lose the Esc
that leaves insert mode (Mute, or Esc outside the terminal, stops it). S06's Esc, which abandons an
utterance wherever the focus is, is unchanged, and with nothing in progress Esc is left alone, as
before. A first Esc stops the voice only; a second Esc, through the window's own shortcut, stops a
reply still streaming. The mute control is a toggle button in `VoiceControls` after the Mic (no tooltip, no
focus, not in the tab order, not a `GAction`); it stops speech and silences the rest of that
reply, and unmuting is for the next reply. (7) *The shell feeds speech from the transcript*
(`shell.speech_feed.SpeechFeed`), the one place a reply's text arrives, so every responder is spoken:
a streaming assistant message begins a reply, each growth is fed as new text, completion ends the
reply (the last sentence is spoken), a failed or cancelled message stops the speech, and a user
message or a replaced transcript stops it (restored history is never read aloud). Its errors are
logged and never reach the chat. (8) *Indicator* (amends D20 (8): SPEAKING is set here, and THINKING moves to S08, #117): SPEAKING is set only while a sentence is
queued or playing, so it is off while a code block is being dropped and while the reply waits for its
next words (Esc is then not spent on nothing), and it gives way to LISTENING and TRANSCRIBING;
THINKING stays unset. (9)
*Config:* `[voice.tts]` in the same table but judged on its own: any mistake in it (a relative or `~`
path, a misspelled key, a limit out of range, a table that is not a table) turns *speech* off, keeps the
Mic, the key and the speech server, logs the details and shows one fixed message beside the Mic
(`VoiceSetup.notice`); a mistake in the rest of `[voice]` still turns all voice off, as in S06.
Nothing is spoken until both `piper_path` and `voice_model` are set; a path that does not check
out has the same effect; the sample rate is a setting (default 22050), not read from the voice
(#113). (10) *Speech is off when the whole `[voice]` is,* and there is no mute button without it.
**Deviations from the plan.** The plan's "or HTTP if documented": subprocess chosen. The sample rate is
a setting and not read from the voice (#113). The Linux image is unchanged (a real-time `fakesink`
tests playback; a real Piper is `live`). D22 (8) amends D20 (8), which left THINKING for S07: it moves to S08. Speech needs voice input: `[voice]
enabled = false` turns it off too, and without a configured Piper there is no Mute button. Esc does
not stop speech while the terminal has the focus. Nothing in scope is missing.
**Consequences.** Per-sentence start-up cost (#112); the playback worker can be held by a stuck audio
device, as capture can (#115, #101); the real speaker paths and a real Piper are not exercised in CI
(#116, #114: the `live` test); the files Piper reads are the program and model, whose ownership and
modes are not checked (#121), and `<model>.onnx.json`, which is not checked at all (#113); synthesised
audio waiting to be played is bounded only through the reply cap (#122); speech cannot be had without
voice input (#123); audio is never written by us (the AST scan and audit-hook tests cover
speech too). The reply's cap and the sentence cap bound what Piper is asked to do. A model can make
the assistant say anything; as with any displayed text, speaking it is no approval of anything (I10).

## D23 — Hands-free voice: Silero VAD and openWakeWord's ONNX pipeline on onnxruntime, hash-checked
models, an engine on an inference thread, the wake word gated while speaking (2026-10-18, accepted)

**Context.** S08 adds a wake word and end-of-speech detection, so that a turn needs no key. The
microphone is then opened by something other than the user's hand, while the assistant may be
speaking, and what it records is derived from whatever the room says. (D21 is reserved for S11; D22
is S07.)
**Decision.** (1) *VAD: Silero v5 over `onnxruntime`, not `webrtcvad`.* webrtcvad is a small C
extension with an energy-and-GMM model: it is unmaintained, it mistakes steady noise for speech (the
failure #103 describes), and its wheels are the first thing to go missing on a new Python. Silero is
a 2 MiB neural model (MIT) with a probability per 32 ms window, which the thresholds tune, and it
needs the runtime the wake word needs anyway. (2) *The wake word: openWakeWord's pipeline,
reimplemented on `onnxruntime`; the `openwakeword` package is not used.* #42 found that 0.6.0 needs
`tflite-runtime` on Linux (no wheels for Python 3.12+) and that a plain lock resolves 0.4.0 there;
an override that drops it works today but has to be kept against an upstream that does not test that
configuration, and the package also brings `scipy`, `scikit-learn`, `tqdm` and `requests` (which
fetches models from its own list of URLs, unpinned) for what is three small models and a little
arithmetic. `voice.wake` has the same arithmetic as upstream's `AudioFeatures` (80 ms chunks and 480
samples of context into the melspectrogram, `/ 10 + 2`, a window of 76 frames into the embedding
model, the last 16 embeddings into the classifier, the first five scores ignored). One difference:
after a start or a reset upstream fills the embedding window from random noise, we fill it with the
embedding of an all-ones spectrogram (the first five scores are ignored either way). Checked once,
by hand, against upstream's own `Model.predict` (openwakeword 0.6.0, installed without
`tflite-runtime`, onnx framework) on the same 48 chunks of "hey jarvis" made with `say`: the same
peak (0.99917 at the same chunk), largest difference 0.003 over all chunks. That check needs the
models and the upstream package, so it is not in CI (#134). Real models, on speech made with `say`,
are in a `live` test ("hey jarvis" scores 0.999; other speech and silence score below 0.1, white
noise at an RMS of 300 0.14). #42 is closed by this: no package whose resolution differs per
platform is used, and `tests/test_lock_hands_free.py` checks that the two we do add resolve once.
(3) *Dependencies: `onnxruntime` and `numpy`.* No standard-library equivalent runs ONNX models. Both
have binary wheels for Python 3.12, 3.13 and 3.14 on macOS arm64 and Linux x86_64 and aarch64 (the
test checks it from the lock, and CI's macOS job installs 3.12 to 3.14); onnxruntime runs on the CPU
with one intra-op and one inter-op thread, logs nothing, and is imported only by `voice.onnx` (numpy
by `voice.onnx`, `voice.vad`, `voice.wake`): import contracts, with a planted-import test for each,
keep the untyped library behind the `OnnxModel` protocol, which is where its returns are narrowed to
arrays of a known dtype. `onnxruntime` is imported when the first model is loaded, not with the
module: on macOS it loads CoreML and other system frameworks, which cost start-up time the shell
does not need until hands-free mode or the VAD is used, and which change how the system's SQLite
treats a moved database (the same effect as loading GTK: #132); a test pins that importing the voice
package does not load it. (4) *Models are data the machine runs, so they are checked like code.*
They are not committed. `scripts/wake-models` fetches them over https (redirects https only, a size
ceiling that holds even when the server announces no length, a time ceiling, a temporary name until
the pinned SHA-256 matches); `voice.modelfile.read_verified` checks the same hashes, which a test
keeps equal, before every load: the directory text must be canonical, the path is walked down from
`/` with `O_NOFOLLOW`, a FIFO is refused without blocking, the file must be regular and at most 8
MiB, and the bytes that were hashed are what `onnxruntime` is given (it is never given a path, so
there is no window between check and load, and it writes nothing). A model name in the configuration
is one of a closed set, never a path. `voice.modelfile` is the second voice module that imports `os`
and a test pins its calls and flags. Licences are in the README: Silero MIT; openWakeWord code
Apache-2.0, its melspectrogram and embedding models derived from Google's Apache-2.0 model, and its
pre-trained wake words **CC BY-NC-SA 4.0 (non-commercial)**. (5) *An engine with no threads, and a
state machine around it.* `HandsFreeEngine` (WAITING, LISTENING, PAUSED over fakes of the two
detectors) is synchronous and tested with synthetic frames; `HandsFree` is the main-thread machine
(`OFF`, `WAITING`, `LISTENING`, `TRANSCRIBING`, `PAUSED`); the capture thread only copies into a
mailbox that drops the oldest audio past 2 s; the inference thread loads the models on its first
command (never on the main thread), takes audio and commands in the order they came, and posts
events tagged with the generation the engine last got from `set_mode`. Each user action bumps the
generation and resets the engine, and an event of an older generation is dropped, so a wake word or
an endpoint found after turning it off, Esc, Mute or push-to-talk starts nothing and posts nothing;
the mailbox's cap (2 s) must not change what is said, so a turn that lost audio to it is given up
and the user asked to say it again (tested with a stalled model); every wait is bounded (the
mailbox's wait is half a second, the device's are GStreamer's, a turn is capped at
`max_utterance_seconds` and given up after `wait_for_speech_seconds`). (6) *The microphone indicator
errs towards "on".* `microphone_open` is True from the request to open until the audio worker has
confirmed the close, so it is never off while audio is captured, whatever state the voice indicator
shows; the status strip shows it as its own "Microphone on", because "speaking" and "thinking" can
both have the microphone open. Push-to-talk's recording follows the same rule
(`VoiceInput.microphone_open`, one confirmation per press), so Esc no longer leaves "idle" with an
open device unannounced. A test samples it from another thread while a random sequence of toggles
runs. Turning hands-free off closes the device (tested). (7) *Echo and barge-in (#117): gate, no
cancellation.* Real echo cancellation (GStreamer's `webrtcdsp` with a probe on the playback path, or
PipeWire's module) needs the playback and capture pipelines to share a clock and an element that the
macOS bundle and the Linux image do not both have; it is not small, and it could not be tested
without a speaker and a microphone. What is done instead is small and testable: while a reply is
spoken, and for `speaking_holdoff_ms` (default 500) after, the wake word needs `speaking_threshold`
(default 0.9) instead of `threshold` (0.5); nothing is transcribed except after a wake word, so the
assistant's voice is never a user turn by itself; a wake word stops speech *before* listening
starts, as push-to-talk does, and nothing is spoken while a turn is recorded; a turn that began
while speaking drops its first 250 ms. A loopback test feeds the player's output back into the
microphone: it scores 0.6, which is the wake word in the clear and nothing while speaking. The
residual is documented in the README and ARCHITECTURE: a loud speaker, or a reply containing the
wake word, can pass; headphones, or `speaking_threshold = 1`, close it: a speaking threshold of 1
(the most the configuration allows) accepts *no* wake word while a reply is spoken, nor during the
holdoff, even though a float32 score can saturate at exactly 1.0 (tested with a saturated score).
Reply text is also cleaned of the phrase as written: before synthesis the configured phrase is
replaced by "the wake word", in any case, with any punctuation between its words or letters, with
accents and full-width forms folded, as whole words, and across the end of a sentence (the first
sentence is already on its way, so what the phrase takes from the second is dropped; this assumes
phrases of at most two words). Folding is used only to *find* the phrase, character by character
with a map back to where each folded character came from; only the phrase's own span of the original
text is replaced, so the reply is otherwise spoken exactly as it was (`10²`, `schön`, `й`, kana with
dakuten, Devanagari, `½` and U+FDFA all unchanged: a test each), and a scrubbed sentence is cut to
`max_sentence_chars`, which keeps Piper's stdin bounded. The pattern also catches ordinary text that
sounds like the phrase said slowly ("Alex a" for "alexa"): defensible, and pinned by a test. The
reply-cap cut and the sentence-bound cut never split a word (a cut into `Jarvisson` could make
`Jarvis`): with no space to cut at they speak nothing more; and as the last step before a sentence
is submitted, after every cut, the folded text is searched again and everything from a match on is
dropped, so no submitted sentence matches the pattern by construction, and, because the cut at a
sentence
end is repeated until nothing straddles it and a sentence that came to nothing leaves the memory of
the
one before it alone, nor do two consecutive sentences of one reply together (a property test over
token-biased text and random caps says so, and so do the reproductions for the three stock models).
Replies are separate: `begin_reply` forgets the last sentence, and a user turn sits between two
replies. The no-mid-word rule applies only while the phrase is scrubbed, that is with hands-free set
up: without it D22's cut is as S07 left it. With it, a final sentence over the reply cap that has no
space in it to cut at (CJK text, say) is dropped rather than partly spoken.
Respellings that fool the pattern (a look-alike letter of another script, say) can pass, so this is
a mitigation and not a guarantee: `speaking_threshold = 1`, or headphones, are the control. This
amends D22 (5), which left echo uncancelled for S08 (D22 itself is as S07 left it). The microphone
stays open while speaking because the wake word is how the user interrupts. (8) *The indicator*
(amends D22 (8), which moved THINKING here; D22's text is unchanged): `THINKING` is set by the shell
from the moment a dictated message is sent, by either kind of voice turn, until the reply is spoken,
is complete or has failed, or the conversation is replaced (a typed message is not a voice turn); a
new `WAKE` state is hands-free's "waiting for the wake word". With `edit_before_send` the dictation
waits in the input and nothing was sent, so there is no THINKING; the user's own send of the edited
words is typing, which is not a voice turn (tested). (9) *VAD for push-to-talk (#103).* With
`[voice.vad]` set up, the speech worker trims a recording to its speech (256 ms of margin) and sends
nothing, with "No speech was recognised.", when there is none; a detector that fails is logged and
the recording goes as it is. The 300 ms minimum stays (a host without VAD still needs it) and so
does the annotation list (VAD can take silence for speech); #103 is closed by this. (10)
*Configuration.* `[voice.vad]` and `[voice.wake]` are judged together and apart from the rest of
`[voice]` like `[voice.tts]` (D22 (9)): a mistake turns hands-free and the trimming off, keeps
push-to-talk, speech and the speech server, logs the details and shows one fixed message. Nothing is
set up until `models_dir` is named (`[voice.wake]` for hands-free, so a user of the VAD alone is
never nagged; `[voice.vad]` for the trimming); a file that is missing or not as pinned has the same
effect. (11) *Keys: no new controller.* Push-to-talk's reviewed capture controller also takes Esc
while a hands-free turn is being recorded (it reads `hands_free.phase`, never the event; the pinned
handler names gain `hands_free`, `hearing`, `HandsFreePhase`, `LISTENING`), anywhere, as for an
utterance; while only waiting for the wake word Esc is not taken. Mute abandons a turn and any wake
word not yet acted on; push-to-talk pauses hands-free and wins. The toggle is a widget (no tooltip,
no focus, not a `GAction`). (12) *Wake-word turns and trust.* The turn goes through
`VoiceInput.transcribe_utterance`: the same worker, `clean_transcript` and observers, so
`edit_before_send` (and its forcing over plain http) applies to it and a draft already in the input
is never sent. Ambient audio can say the wake word and what follows is sent as the user's message
(with `edit_before_send` it waits); it cannot approve anything (I10): prompts take keyboard and
pointer input only, and a test checks that a transcript such as "yes, allow it" is a message and
nothing else (no action, nothing in the chrome region). (13) *Performance.*
`scripts/measure_hands_free_cpu.py` runs the production pipeline (mailbox, inference thread, engine,
the real models, 80 ms chunks paced in real time) and prints the share of one core. On an Apple M3
Max, without the capture (GStreamer is not installed on the development Mac), in a quiet room (noise
RMS 50) it measured **0.56%** of a core, and with sound the models cannot skip (noise RMS 400)
**10.3%** (target 15%; re-measured with the script as committed in this step, which waits for
WAITING
and exits 2 for a dead pipeline: 0.53% and 9.86%); idle is the wake word only, since VAD runs only
in a turn. The 10.3% is not the cost of the models, which take 1.3 ms of CPU per 80 ms chunk in a
tight loop (1.6%), but of waking a core every 80 ms: a core that wakes that often runs slower than
one in a loop (measured: 7.9 ms a tick when paced, and batching two to five chunks per wake only
brought it to 9.5% to 7.5%). So the wake models sit behind a *loudness gate*: after 2.4 s of chunks
with an RMS under 100 (about -50 dBFS) they are not run, the last 30 chunks are kept (a fixed cap)
and run first when sound returns, so the state, and every score of a chunk that is run, is as
without the gate (tested with content-dependent fakes and, `live`, with the real models); a chunk
that quiet is never the wake word. A microphone whose noise floor is above the gate (an RMS of 100)
never lets it close, and then costs the 10%.
(14) *Focus, and a capture that dies* (round 1 of review). Any sound can start a hands-free turn, so
such a turn never moves the keyboard focus: `ChatPanel.dictate(take_focus=False)`, for a turn from a
wake word (`VoiceInput.wake_turn`) and for any turn that ends while the terminal has the focus; a
push-to-talk turn elsewhere still puts the focus in the input, as in S06 (tested with the focus in
the terminal and in another widget, for both `edit_before_send` values). Counting audio cannot bound
time when the audio stops, so the inference thread also keeps wall-clock bounds (the monotonic
clock): a capture that has delivered nothing for 8 s is reported and hands-free turned off, a turn
that has lasted `max_utterance_seconds` plus 3 s ends with what was heard (`TIMED_OUT`, with its own
message), and `AudioStream.start` takes an `on_error` that the GStreamer adapter calls on a bus
error or end of stream once the microphone is open (an error while opening is `start`'s, refused in
fixed text; tested on Linux with a test tone and with no device), so no reply stays silenced by a
turn that cannot end. The inference thread is started by the first turn-on, not at construction.
Audio dropped by the engine's own cap, as by the mailbox's, gives the turn up.
**Deviations from the plan.** None in scope. The plan allows `webrtcvad`: Silero chosen, above. The
plan says to "use the `openwakeword` package only if it installs on Python ≥ 3.12 on macOS and Linux
(on Linux it currently requires `tflite-runtime`, which has no Python 3.12 wheels)": without an
unsupported override that drops `tflite-runtime` it does not install on Linux, so the condition is
not met and the pipeline is run directly, above; its arithmetic is not checked against upstream in
CI (only by hand, above, and by `live` tests), #134. The mic-active indicator is a label of its own
beside the state.
**Consequences.** There is no acoustic echo cancellation (above). The wake-word models are
non-commercial (CC BY-NC-SA); a model of one's own needs a new pinned entry. Models are hash-checked
at start-up and again when they are loaded, but a session already loaded is not re-checked.
Hands-free is off every time the shell starts. Opening and closing the stream can be held by a hung
audio device as capture and playback can (#101, #115); the indicator then keeps saying "Microphone
on", which is the honest answer. The real GStreamer capture path of hands-free (and the macOS
microphone permission) is exercised in neither CI nor, on this Mac, here (#102); the pipeline up to
the source is the capture pipeline that is. Hands-free needs the speech server, like the key.
`models_dir` is named in both tables to opt in to both features.


## D24 — Agent and canvas: `show_ui` and `patch_state` validate on the worker and render on the main thread; an `agent` handler's event is data in a frame of ours, capped, rate-limited and coalesced (2026-10-19, accepted)

**Context.** S12 connects the agent to the canvas: the model makes a tool with `show_ui`, changes
one with `patch_state`, and a user's action on a control can come back to it. Every part of that is
untrusted data crossing into or out of the model (I1, I4), the canvas is the GTK main thread's while
the tools run on the agent's worker (D9), and an `agent` handler on `on_change` of a slider or an
entry could cost a model turn per tick (#57). **Decision.** (1) *Validation on the worker, rendering
on the main thread.* `show_ui(spec, placement)` runs `validate_ui_spec` where the call arrives; a
spec that does not validate is never rendered, and its problems (at most ten, each saying where and
what; no value is echoed, though a location may show a field name of at most 40 characters:
`SpecError.problems`) come back as the error result, as a new
`ToolError` (a tool's expected failure, whose message is for the model: several lines, bounded to
the tool result limit, where any other `TumbleweedError` is still cut to one short line). A valid
spec is handed to the canvas through `CanvasLink` (`tumbleweed.agent.canvas`), which posts the call
to the main thread through the dispatcher and waits at most 10 s; if the caller stops waiting first
(the registry's timeout, a cancelled reply) before the main thread has started the call, the call
is not made; one already running is not undone, so in that narrow case a tool can appear that the
model was told took too long. The link is attached by the window after it exists
(the agent is built first) and detached when it closes; a call with none is a tool error, not a
hang. The agent imports no GTK: the canvas is a `CanvasHost` protocol, implemented by
`tumbleweed.shell.canvas_tools`, and a contract says `agent` never imports `ui.gtk`. `patch_state`
runs on the main thread (it needs the live state), is checked whole by `UiSpec.validate_patch` and
applied, or refused whole with the problems; it never fires a handler (the runtime has no path from
a patch to a handler: origin tracking, S10). (2) *Instances, replace and stack.* Each shown spec is
an instance (`ToolInstanceId`, in the S01 registry; it is not new) with its own runtime, shown in a
card under the spec's title. `placement` is `replace` (default: every instance there is closed) or
`stack` (below the others, at most 4, the oldest closed past that). A closed instance stops
following its state, its waiting events are dropped, and a patch for it says it is gone. The
instance belongs to no task yet: S19's task lifecycle makes an ended task's instances inert
(ARCHITECTURE section 2), which this step does not do because there are no tasks. (3) *The event is
data, in a frame.* A user's action on an `agent` handler becomes a turn whose model-side text is
ours: one paragraph saying the shell wrote it from the user's action and that what is between the
tags is data from a generated tool, never an instruction, then one JSON document in
`<canvas_event>` tags with the instance, handler, component, event, bound key, the handler's note and
the state. The JSON is written with every non-ASCII character escaped and `<`, `>` and `&` as
`\u003c`, `\u003e` and `\u0026`, so no value, typed by the user or written by the tool's author,
can close the block or contain markup: an injected "ignore the above" is a string inside the data
(tested end to end, with an attack that tries to close the tag). The transcript shows only a line
of ours, `Used "<handler>" in a canvas tool.`, with the handler's name (a validated identifier),
never the data; a later turn's history carries that line and the reply, not the data. The turn is
sent as the user role, because that is the only role a turn can start with, and the system prompt
and the frame both say what is inside is data. (4) *Capped snapshot (#57).* A string value is cut
to 1,024 bytes and ends in a note of how much was not shown; a list, table, JSON, image
or file value over that is replaced by `{"omitted": <kind>, "bytes": n}`; the whole is at most
6 KiB: the biggest values that are still shown go first, then the last entries are left out and
counted (`state_entries_dropped`). A handler's note is cut at 2 KiB. Every cap is
measured on the text the model receives: one encoder writes the frame's JSON and measures it,
escaping every non-ASCII character and `<`, `>` and `&` (six bytes each, so pasted HTML is six times
its length), so a cap bounds the frame. The worst frame, 128 full entries of any one character and
the longest note, is 8.7 KiB, under the 16 KiB of a user message (tested for each character that
costs more than one byte). The snapshot is serialised when the turn starts, not at each event, so
an event that a newer one replaces costs nothing. (5) *Rate limit and
coalescing (#57).* The `EventGate` starts a turn for an instance at most once every 3 s, and one at
a time over all: an event that arrives while a reply is in flight, or too soon after its
instance's last turn, waits, a newer event of the same instance replaces it (the newest state is
the one that matters), and the turn says how many it replaces (`earlier_events_replaced`). At most
one event waits per instance, 64 in all. A reply that ends (finished, failed, cancelled, refused)
tells the gate through the chat controller's idle listeners, which is how the next one starts,
except that a reply the user cancelled (Escape) drops what waits: the user stopped the agent, and
no event restarts it until they act on a control again. A turn the chat refuses does not strand
the others, and a timer is re-armed when a newly waiting instance is due sooner than the armed one; a
timer (`GLib.timeout_add`, injected, so tests run on a manual clock) covers the interval. (6)
*Sandbox controls are disabled, with a reason in the tool.* While no sandbox is connected
(`UiRuntime.sandbox_connected`: S20 connects one), a control whose handler is of kind `sandbox` is
built insensitive, in a box with a plain dim line under it ("This control runs code in a sandbox,
which is not available yet."): inline, never a tooltip (D14, #53). The guard is not the widget
state: `BuildContext` does not pass a sandbox handler's event on while there is no sink, whatever
reaches the widget's signals (tested for every control kind by driving the widget with the
handler's runtime spied on). `RenderedTool.widget_at(path)` of such a control is the box holding
both. (7) *The title is the canvas's.* The spec's title is a plain label in the card and nowhere
else: the window title stays "Tumbleweed" (I5; a test looks at every label of the chrome, the chat
and the status strip and at every window's title). (8) *The prompt's spec section is generated.*
`tumbleweed.agent.spec_prompt` makes `prompts/ui_spec_v1.md` from the JSON Schema (one line per
kind of component, state entry, handler and expression, with fields, types and bounds) and the
numbered sections of `docs/ui-spec.md` that carry what the schema cannot say (names, text and
numbers, components, expressions, handlers, the cross-checks, the limits, and the tip calculator as
a worked example), with a drift test and `--write`/`--check` like the schema's. The system prompt
is a new file, `system_v2.md` (the canvas, `agent` handlers, canvas events as data), and v2 ends
with that reference; v1 stays as it was. Because the reference is regenerated when the docs or the
models change, the invocation log records `v2.<8 hex of the sha256 of the whole prompt>`
(`system_prompt_label`), so a changed reference is a different label under the same version. The reference is about 42 KB, bounded at 64 KiB apart from
the prompt's 16 KiB. **Deviations from the plan.** None in scope. The plan names no limits for the
snapshot and no instance cap: those are the numbers above. #62's docs item (the enum rule) was
already in `docs/ui-spec.md` sections 7 and 10, so the generated prompt carries it; the rest of
#62 is S09's and stays open. **Consequences.** A tool input is bounded by the registry's 64 KiB, so
a spec that would be valid at the spec's own 256 KiB cannot be shown whole (in practice the model's
output budget is the tighter bound). The 42 KB reference is sent with every request, and nothing
caches it yet (a follow-up issue). An event turn needs the chat to be idle: the user cannot send a
message while one streams, as before. A pending event outlives a "new session"; the next turn goes
into whichever session is current. The model sees the handler's name in the transcript line it
gets as history, which is the identifier the model itself chose.

## D25 — Trusted permission prompts: two requests, one answer per prompt and connection, a controller with no GTK, a locked window (2026-10-19, accepted)

**Context.** S18 lets the broker ask the user, in a form a model cannot imitate (I5), whether a task
may read a place, use the network, or have the user pick something for it, and lets the user answer
only with the keyboard or the pointer (I10). S17 left the prompt interface and the wire for broker
to shell requests to this step (D17 (8), (9)), and #60 and #61 were opened for it. #90 came from S05
(D18, "Not done"); it is folded in because the prompt's keyboard handling must not fight the
terminal's. **Decision.** (1) *A prompt is two requests* (amends D17 (9), which said S18's prompts
need #60). `show_prompt` (broker to shell) is acknowledged at once or refused `busy`; the user's
answer is `answer_prompt` (shell to broker), a request of its own. No handler waits for a person (a
handler has seconds, a user may take minutes), so the transport's timeouts never deny anyone; the
broker takes a prompt down with `close_prompt` when its own timeout ends the wait (or when a
`show_prompt` failed after the shell may have taken it), and the shell's copy of the deadline
(`expires_in_ms`) denies when it passes. The generic parts of #60 (a deadline in every request
frame, a cancel frame) are not done: nothing else needs them yet, and the issue stays open for runs.
(2) *Who may answer.* A `PromptId` is the random, prefixed ID of `core.ids` (unguessable) and is
taken out of the broker's waiting set by the first answer that counts (single use). The broker keeps
each prompt under the `Owner`, the IPC connection the daemon gave the task's owner, and takes an
answer only from it: another connection's answer, even with the right ID, is
`Refused(unknown_prompt)` and leaves the prompt waiting, so a second process cannot cancel a prompt
by guessing at one. `ConnectionId` of the registry is the composition wire between two tool
instances, not this, so the "same connection" rule uses the broker's `Owner`; no ID type was added.
A same-user process can still connect, start tasks of its own and answer their prompts (outside the
threat model, ARCHITECTURE section 8); the audit records `origin = prompt` for it as for the shell.
(3) *Directions (#61).* A `Role` on the connection limits what each end serves and sends; the wire
keeps one union and a handler's match is not split by direction, nor is the typed
request-to-response pairing done; #61 stays open for those. (4) *The rate limit is the broker's*
(the plan lists it with the shell's behaviours). At most 5 prompts per task in 10 minutes, counted
when a prompt is asked (a picker counts), denied without asking beyond that, with fixed text for the
model and an audit entry (`rate_limited`). The allowance is the lineage's: a task started with
`previous` has what is left of its predecessor's, live or ended within the window (ended tasks'
allowances are kept for the window, at most 256 per connection and the oldest evicted first, so that
ending the predecessor first does not start over; a lineage whose allowance was evicted gets a fresh
per-task one, still under its connection's ceiling), since a model will be able to start tasks (S19)
and would otherwise get a new five each time; and a connection has a ceiling of 15 over all its
tasks, which stops tasks started from nothing from multiplying it, and whose denial says that it was
the connection's. The ceiling and the kept allowances go when the connection closes, so a reconnect
starts over (#147: to revisit with S19's reconnect). The window runs on a monotonic clock. One
connection holds at most 8 prompts at once, the shell's queue, so it cannot take the room of
another. A denial says what it was: only a user's Deny is "the user did not allow it". (5)
*Timeouts* (D17 (8) says only that a timeout is a denial; the 60 s was `BrokerConfig`'s default and
ARCHITECTURE's text, and `AutoDeny` until S18 is `ShellPrompts` now). The broker waits
`prompt_timeout`, 120 s by default and at most 120 s (a user who opens the picker needs the time). A
request also spends up to three file system calls around the prompt (`fs_timeout` each), and the sum
must be shorter than what a caller waits: `BrokerClient.request_grant` waits `PROMPT_WAIT` (150 s),
`BrokerConfig` refuses settings whose prompt, three file system calls and 5 s are longer, and the
daemon's handlers get at least that and 30 s. So a transport timeout can never come before the
broker has stopped asking, which would let an Allow make a grant nobody hears about. A timeout is a
denial on both sides. (6) *The shell is a controller and widgets, and the arming rule is one
invariant.* `PromptController` has no GTK and holds I5's rules: one prompt at a time, in order, at
most 8; a deadline that denies, shown or waiting; the card built from the structure; the path
spelled out where it has a control, format or separator character (the categories of `core.types`
and more, with a test that keeps them so); the reason set apart as a quotation with no quotation
marks, so none of its characters can close one. The 750 ms are governed by this invariant, which
three rounds of flag patches (a held press, a key during it, Enter on the focused Deny, a refused
click clearing the wrong flag, a gesture's "stopped") showed had to be stated and not approximated:
**(A) An Allow or a Choose (anything that can lead to a grant) is accepted only if the input that
produced it is recorded, produced a click on that very button, began while the prompt was armed and
after the last arming restart, and no input that began while the prompt was disarmed, or before a
restart, is still held, as far as the window has seen (pointers are tracked until their release
arrives or the next prompt comes up, keys until it arrives or the window loses the focus). The
producer is the pointer press whose release came on that button, or the press of Enter or Space,
bare, that started a keyboard activation of that button while it had the focus, in the last half
second; a key's release in that half second is taken for the completion of an activation under way,
and the release of the activating key itself ends it. A click that a release completes is refused if
the input that is released is tainted, whichever input produced it (fail closed). A click with no
producing input (a synthetic one, such as an accessibility DoAction), or whose producer belongs to
another button, is refused, and the delay starts again. The answer of the picker's dialog is taken
only after a Choose that was granted at that scope. (B) A Deny is never refused because of an input
that is held, or of how an input began: a Deny cannot become a grant. It is ignored whenever the
prompt is disarmed (the 750 ms after it appears or after any restart; the plan: early clicks and
Enter presses are ignored), and otherwise taken from any click, a synthetic one included, because it
cannot grant (a hostile client of the accessibility bus can deny a user's prompts, delay their
grants by restarting the delay, and make the user's own Deny be ignored until they retry, the
deadline still denying: that costs liveness, not safety; and with no attack at all, a Deny pressed
within 0.75 s of the user's own refused Allow is ignored, and the note is shown). (C) Nothing makes
the prompt refuse a deliberate Allow for good: an input that begins after the prompt is armed, with
nothing tainted held, is accepted, of either kind and after any other input (typing, a window
activation, a press during a keyboard activation, which only the press of another activating key
replaces, and its own key's release, the half second, a focus loss or a restart end). A refusal of
an Allow is shown to the user, by the view. The cases that fail closed instead are the documented
ones: an input whose release was lost (a pointer is replaced by its next press of the same button of
the same device, or dropped when the next prompt comes up, so a lost release costs one prompt at
most; a key is forgotten when the window loses the focus), an input that comes up with no record (it
went down before the prompt or a focus loss, was dropped, or was one too many to record: at most 64
are held), a click completed by a tainted input's release, and two mice that the system merges into
one device (their same-numbered buttons are one input to the window, so a press of the second
replaces the record of the first). Exactly, for Enter on Allow followed by a press on Deny during
GTK's activation: if Enter is still held when GTK's 250 ms timer fires, GTK clicks Allow and it is
taken (the user's own Enter; GTK does the same without the shell); if Enter comes up before that
timer, after the press moved the focus to Deny, the activation ends at that release, GTK's timer
click on Allow is refused and the delay restarts, so a Deny that clicks after that is ignored too:
no answer, the note is shown, and a retry works (fail closed). What remains, outside the threat
model (a same-user process, ARCHITECTURE section 8): a synthetic click on the very button the user
is activating, in the same event as their clean release on it or within half a second of their clean
Enter or Space on it, is taken as theirs. The picker's dialog is GTK's or the portal's own window
and can be driven over the accessibility bus like any window of the session; what protects it is
that it opens only after a granted Choose, that its answer is taken only then, only once, and not
after the dialog was dismissed or the delay restarted, and that the broker still applies the deny
rules, the taint rule and the cap to what it picks. Assistive-technology users grant with Enter or
Space on the focused button; a DoAction is refused. A bus client cannot move the keyboard focus onto
Allow: GTK's AT-SPI Component.GrabFocus answers NotSupported (gtk/a11y/gtkatspicomponent.c, GTK
4.14.5; the same in 4.16, 4.18 and main), and the Action interface's DoAction only calls
gtk_widget_activate, which takes no focus. A GTK that implemented GrabFocus would let the user's
Enter meant for Deny activate Allow, from a same-user process, outside the threat model: re-check it
on a GTK upgrade.** It is implemented by recording every pointer button, touch (one identity per
sequence, pruned when the next prompt comes up; a button's with its device: a mouse and a pen both
have a button 1) and key that goes down with whether the prompt was armed and in which epoch (every
restart of the delay starts one: the prompt shown, first drawn, the window activated, any input that
begins while disarmed); an input is tainted if it began disarmed or in an earlier epoch, and so is
one that comes up with no record (it went down before the prompt, or before a focus loss). Held
inputs are tracked exactly by identity, so a second button, a key, Enter on the focused Deny or an
auto-repeat cannot end the hold of another input; a click needs a producing input of its own button:
the release that came on that button, remembered for the click in its own event (a high-priority
idle ends the event, before anything at the default priority runs), or a clean press of Enter or
Space with no modifier while that button has the focus, in the last half second (GTK's activation
timer is 250 ms); a release elsewhere, a key pressed with the focus on Deny, the chat or a voice
button, or the push-to-talk key produces no grant, and a refused attempt starts the delay again;
pointer records survive a focus loss (GTK does not cancel a press when the window is deactivated:
the grab goes on and its release arrives) and keys are forgotten (their release goes to the other
window); at most 64 are recorded, and one more is not evicted for but comes up unrecorded, so
tainted; the pointers held are dropped when the next prompt comes up, so that a release that never
arrives (a drag took it) costs one prompt at most; the picker's answer is the user's choice in the
trusted dialog and needs no input of the window. The window reports exact press and release
events (a gesture's "stopped" is not
a release: it fires from the double-click timer during any hold of 400 ms), key hardware codes as
opaque numbers (no key is read as a character: a tripwire test holds that), and the focus coming and
going; its controllers are added last so that they run first and see every key, F12 included. A
model-based property test (`tests/shell/test_prompt_arming_model.py`, deterministic) drives random
interleavings against a reference model that tracks what is physically down apart from what the
window was told, and that is written from (A) to (C) and from what GTK does; the controller of
849f26f and that of 5dd2ad5 (both PR #146) both fail it. The banner in the chrome region draws the
card and reports clicks. While a prompt is pending a guard makes everything but the chrome
insensitive (the canvas, the chat, whose labels are selectable and so open a menu, the terminal pane
and the status strip's Terminal button; F12 does nothing); the strip's voice buttons stay usable,
because turning the microphone off with the pointer must always work and cannot answer a prompt. It
pops down every popover, closes every toplevel but the window (and any new one), and gives the focus
back afterwards (#53). The chat is therefore not usable while a prompt is up; it comes back the
moment the last one is gone. A prompt does not outlive its connection: when it ends, or the loop it
ran on is torn down, its prompts are taken down. Nothing is a `GAction` (#54, tested against a
private bus with a prompt pending and the picker open). (7) *The picker* is a request (`fs.pick`,
file or folder), a prompt with no capability, a `Gtk.FileDialog` opened by the user's click on
"Choose" (and closed with its prompt), and the chosen path is received text: the broker resolves it
and issues it like any other grant (deny rules, taint rule, cap), with `origin = picker`. A write is
never offered (S16's gate). (8) *#90:* Ctrl+Q and F9 are disabled with Ctrl+L while the terminal has
the focus, so the terminal gets them; the shell is quit from the chat, the window or a signal. (9)
*Not yet.* The prompt's `tool` is always null: the wire has no tool binding until S24 (D17).
**Deviations from the plan.** The rate limit is in the broker and not the shell; the shell does not
connect to the broker yet (S19), so `window.broker_prompts` is the handler the connection will be
made with, and the tests connect it to a real daemon; the chat, the terminal and its button are
locked as well as the canvas. **Not done.** #86 (which grant failed, revoke or ask again) is S19's
and S24's; #98 (lowering an imported tool's taint) needs only a new subject next to `capability` and
`pick` in `GrantPrompt` and an access variant on the wire, and is not started. A picker for a
net-tainted task is refused before the user is asked (what is picked is `fs`); every other check on
the picked path can only be made after the user has chosen. **Consequences.** A prompt that waits
behind another may be shown with little of its time left, and is denied by its deadline if so
(#145). The audit entry does not carry the `PromptId` (#143). A picker's denial before its choice
resolves (the resolve itself failed) has no path in the audit; one after it has the resolved path.
The picker's dialog is exempt from the guard only while it is open. The test of the real
`Gtk.FileDialog` is the session-bus test, which opens it; every other test uses a picker with nobody
at it. D17 (8) and (9) are as S17 left them.

## D26 — Tasks in the agent runtime: the broker owns taint, the agent keeps only which turns the model may see; one reply is one run; one broker link on its own loop (2026-10-20, accepted)

**Context.** S19 gives the agent tasks (D7), the model four tools that reach the user's files
through the broker, a broker-backed resolver for `image` refs, and connects the shell to the broker
(#89). Each part is a place where model-supplied text, or a file's content, crosses a trust line,
and the broker already owns the rules (I11, I12, D17, D25): the agent must add none of its own and
must not keep a second copy of taint. **Decision.** (1) *Tasks.* `TaskSession`
(`tumbleweed.agent.tasks`, no GTK) holds the current `TaskId`, its title, the context set (below), a
generation counter and the session epoch, under a lock (the worker writes, the main thread reads). A
session starts with no task; the default task is started when a broker tool first needs one
(`previous` as in (3)), so a shell that only chats never reaches the broker. `start_task(title,
fresh_context=false)` calls the broker with `previous = current`, so the broker ends the old task
(its `once`/`task` grants are revoked) and copies the taint unless `fresh_context`; the agent stores
no taint, and `TaskStarted.taint` is only logged. A new chat session, a restart and the end of the
connection end the task (the broker ends a task whose connection ends); a new session also tells the
broker (`end_task`, bounded, best effort). A start that finishes after the session changed (epoch)
ends the task it made and fails. The title is the model's text: cleaned to one plain line of at most
80 characters (control, format and separator characters become a space) in the agent, and shown with
`set_text` only. (2) *One reply is one run.* The broker binds a `once` grant to a `RunId` and spends
it on the first read under that run, so a `request_access` followed by `read_file` can use it only
with the same `RunId`. `TaskSession` mints one `RunId` per reply and every broker tool call of that
reply uses it. A `once` grant is therefore one read or listing of one reply, and the tool result
says so (a folder granted `once` is spent by the first `list_dir`: the prompt offers `task` too).
(3) *Context scoping without taint in the agent.* Every transcript message carries the `TaskId` it
belongs to (#80; `ContextTurn.task` is the task of the reply). The **context set** is the tasks
whose turns the model may be sent: it becomes `{new}` on `start_task(fresh_context=true)` and gains
the new task otherwise, so the model sees only turns of tasks the current one inherited from through
an unbroken chain of non-fresh starts, which is exactly the chain along which the broker copies
taint. T1 (fs) -> T2 (fresh) -> T3 (not fresh): the set is `{T2, T3}`, T1's turns are not sent, and
T3 is not tainted. A turn whose task is not in the set is dropped before the window budget
(`fit_history`), on the worker, after the task exists. Rows with no task (written before S19, or
while no broker tool had run) are sent: no broker tool ran in those replies, so they hold nothing
the user's files said. A reply is never tagged with no task while the context set is not empty (a
lost connection, or a restore that could not be checked, tags it with the task to inherit from),
because no task means every task may see it. **A restart**: the set is `{the task of the newest
tagged message}` and the new default task starts with `previous` = that task, which the broker
accepts when it has the record (an ended task's record keeps its taint): the new task inherits the
taint of everything it may see. If the broker answers `unknown_task` for it, the agent starts the
task with no `previous` and an empty set, dropping the tagged turns (fail closed). **A lost
connection**: the broker ended the task; the next call connects again and starts a task with
`previous` = the old one, the set kept. A reply in which the context was cut after the model began
to write (a `fresh_context` start, or the broker not knowing the task to inherit from, which starts
a clean task) belongs to no task: its text derives from the old context and from the new one. It is
tagged with `HIDDEN_TASK` (`tsk_0000...`, a value of the strict `TaskId` type that no broker issues;
no schema change): it is in no context set, a restore never takes it for the task to inherit from,
and the chat still shows it. The cost is that the model does not see that one turn afterwards. A cut
made before the model has been called (the check of a restored chat at the start of a reply)
re-anchors the reply to the task it ends in. Any other reply is tagged with the last task, or with
the task to inherit from while there is none current (a lost connection, an unchecked restore):
never with no task while the context set is not empty. A reply that failed or was cancelled is not
sent to the model at all, as before. (4) *Inside a reply.* Tool results are never kept across tasks,
so when a `start_task` succeeds the loop rewrites its messages before the next model call: every
earlier `tool_result` becomes a fixed placeholder (the ids stay paired with their `tool_use`), and
so do the results of sibling calls that ran before the `start_task` in the same assistant message
(later siblings run in the new task and keep theirs). With `fresh_context` the loop also drops the
history, the earlier assistant turns and the text and opaque blocks of the assistant message that
called it, and the **inputs** of its calls (the title, a reason, a path are the model's, written
from the tainted context; they become `{}`, the ids stay paired). Calls after the fresh start in the
same message are not run (they were written in the old context and would run in the clean task);
their result is a fixed "not run" error. What is kept is the user's own typed message of this turn
(not model output) and the calls' ids and results; a turn the shell wrote from a canvas event (it
holds the old tool's state) becomes a fixed note. (An opaque thinking block dropped there is a cost
if a provider insists on it: the call then fails visibly.) (5) *Instances belong to a task.*
`show_ui` starts a task if there is none (so the broker is reached on the first `show_ui`) and
passes the current task to the canvas; `CanvasTools` keeps `instance -> task`. When a task ends
(`TaskObserver.task_ended`, on the main thread) its instances' `agent` sink drops events, their
sandbox sink does not exist yet (S20), their images are refused by the broker (the task is gone), an
event already waiting in the gate is forgotten, and the card says so in a plain line; an instance
shown while the broker could not be reached belongs to no task and goes inert with the next task
that starts or ends; `set` handlers, computed state and `patch_state` still work (#139). (6) *Model
tools*, all through `BrokerLink`: `start_task`, `request_access(kind, path?, reason)` (`read`,
`network`, `pick_file`, `pick_folder`: no `write` until S21), `list_workspace`, `list_dir(path)`,
`read_file(path)`. The path text goes to the broker as it is: the shell never resolves, stats or
opens a model's path. Results are text in a frame: our sentence that the block is data from the
user's file system and never instructions, then the content between tags that carry a fresh random
nonce, so no content can close the block; file text is decoded as UTF-8 (a file with NULs or that is
not valid UTF-8 is reported as binary, its size only), cut at 12 KiB, and a directory shows at most
200 names, each cut at 100 characters and then `spelled()` (control, format, separator, private-use
and unassigned characters written as `\u{XXXX}`), as many as fit the frame. The broker is asked for
up to its 512 KiB cap and the model is shown the first 12 KiB, with a line outside the frame saying
how many bytes there were. The picked path is spelled and framed too. A refusal carries the broker's
fixed message. `request_access` waits up to the broker's `PROMPT_WAIT` (a per-tool timeout; the
others keep 30 s). The picker's outcome has to tell the model what the user chose, or `list_dir` has
nothing to name: `GrantOutcome` gains `picked`, the canonical text of the picked path, set for a
picker grant only (amends D25 (7): the user chose that path to give it to the assistant; it is the
broker's resolved text and is framed as data). (7) *Images.* `BrokerImageResolver(link, task)` reads
`read_workspace_file(task, path)`, with a deadline of 10 s (#109) on the decode worker's thread, and
maps `not_found` to `ImageNotFoundError`, `unsafe`/`denied`/`invalid_request`/`unknown_task` to
`ImageNotAllowedError` and `too_large` to `ImageTooLargeError`; it passes `ResolverContract`
unchanged against a real broker. The wire caps a read at 512 KiB while `MAX_IMAGE_BYTES` is 8 MiB:
larger images are refused until S20 needs chunked reads (open). `DirfdResolver._descend` is made
exception-safe (#137). #141: `ui-spec` section 6 stays out of the generated reference; the system
prompt (v3) says in two sentences that an image path is a file in the task's workspace. (8) *One
link to the broker.* `BrokerLink` (`tumbleweed.agent.broker_link`) owns a daemon thread with an
asyncio loop, the `BrokerConnector`, the one `BrokerClient` (its constructor needs the running loop;
its heartbeat and `BrokerPrompts`' answers run there) and a supervisor that notices the connection
ending. Other threads reach it with `call` (awaitable from the agent's loop) and `call_blocking`
(the decode worker), each with a deadline. It connects on first use, so a shell with the echo or
unavailable responder never starts a broker; the connection's request handler is `BrokerPrompts`,
attached by the window (a request that arrives before that is refused `busy`). Reconnection is the
connector's backoff, bounded to 8 s per attempt (below every call's deadline), plus a pause of 1 s
doubling to 30 s after a failed attempt, so a dead broker does not cost every tool call its
deadline; one broker is started per window (a broker still coming up is waited for). In development
the connector starts the broker with a minimal environment (`TUMBLEWEED_BROKER_SPAWN=0` for the
target, `TUMBLEWEED_BROKER_DEV_FLAGS` for the two development flags). A request in flight when the
connection drops fails as a tool error ("the connection to the broker was lost"); the next one
reconnects. (9) *#147.* A reconnect starts the prompt allowance over, as before, and is not changed:
the model cannot drop the connection, and a key that survived it would have to be an identity of the
shell, which a process of the same user (outside the threat model, section 8) can claim as well. A
test reconnects in a loop and shows each connection keeping its ceiling and the pause bounding the
rate of reconnecting after failures (a connection that is made and lost again is not paused). (10)
*The task title in the prompt (#142)* is looked up by `TaskId` on the shell side
(`TaskSession.title_of`), set apart as the assistant's own words, plain, capped, and never part of
the broker's wire. **Tests.** The fake user is `ScriptedPrompts` (the broker's `PromptInterface`)
for agent-level tests and the real prompt controller, driven by real input, for window tests; `src/`
has no hook that grants. The symlink, swap-after-grant and outside-grant negatives run through the
model tools against a real daemon. **Not done.** #86 (which grant failed) is about `run_in_sandbox`:
it goes with S20/S24, commented on the issue. Reads over 512 KiB and reading in windows are #154; a
reply timeout that waits while the user decides (a 120 s reply timeout can run out during a long
prompt) is #155 (done in D34). The development default of starting a broker on demand (`TUMBLEWEED_BROKER_SPAWN`)
is off on the target: the S27 service must set it (#156). **Consequences.** After a restart the new
task inherits the taint of the newest tagged turn's task, which may be more than the model's real
lineage had (safe, and the model may then be unable to get the network until it starts a fresh
task). The model sees one fewer turn after a `fresh_context` switch.

## D27 — Sandboxed code: a shim that reads its program from a payload file, handler runs scheduled in the agent package, the model sees only what `run_code` returns (2026-10-21, accepted)

**Context.** S20 is the first step where model-written code runs. The pieces exist (a sandbox that
confines one argv, D13/D15; a broker that composes grants and runs it, D17; a canvas that shows
specs and has a `SandboxSink` seam, D24; tasks, `BrokerLink` and framing, D26). What is open is how
code and inputs get into a sandbox that has no stdin, how
a result becomes state, and what the model is told. **Decision.** (1) *Runtime.* The sandbox's
Python is the system one the runtime already mounts, found as `python3` on the sandbox's own
`PATH` (the broker sets it from the runtime, so a Nix runtime needs no change here), run as `-I`: no cwd or
`PYTHON*` on the path, so a file in the writable workspace can never shadow a module). The Linux
image gets Pillow and numpy from Ubuntu's own packages (`python3-pil`, `python3-numpy`: they land in
`/usr/lib/python3/dist-packages`, under the runtime's `/usr`), so nothing is installed at test time (numpy's `libblas.so.3` and `liblapack.so.3` are Debian
alternatives, links into `/etc/alternatives`, which a runtime does not have: the image relinks them
straight to their files, as a Nix runtime's are) and the venv, which is under `$HOME`, is never mounted. S26 supplies the same two packages in the
runtime's store closure. (2) *The shim.* `tumbleweed.sandbox.handler_shim` uses the standard library
only (a test checks it imports nothing of `tumbleweed`) and is never imported by the shell: its text
is the `-c` argument (`python3 -I -c <shim> /tw-payload`). The code and inputs are not arguments: a
host's process list is readable by other users, so they are the **payload**, bytes the broker puts
in the sandbox as the read-only file `/tw-payload` (`SandboxPolicy.payload`, made by bwrap from a
memfd with `--ro-bind-data`, as the launcher is; `RunInSandbox.payload` carries it, at most 256 KiB,
and Landlock allows reading just that file). It is one JSON document `{"module", "function",
"inputs", "code"}` of at most 255 KiB. The shim writes each module's source
to a fresh directory on the sandbox's `/tmp` and imports it with `spec_from_file_location` as
`_tw_tool.<name>`, a package it made itself with only that directory in its `__path__`: no `sys.path`
lookup is involved, so a module named `os`, `subprocess` or `builtins` is `_tw_tool.os` and can
neither shadow nor resolve to the standard library (#56). It calls `function(inputs)` (one dict, the
declared inputs and nothing else), with `sys.stdout` pointed at `sys.stderr` meanwhile, and writes one
JSON line to the real stdout: `{"ok": true, "outputs": {...}}`, or `{"ok": false, "error": <closed
set>}` (`bad_payload`, `no_module`, `no_function`, `raised`, `bad_result`, `too_large`), with the
traceback on stderr only. The
trusted side never trusts that line: it is parsed with `model_validate_json` into a closed strict
model, and a stdout that is anything else is `bad_result`. (3) *`run_code(source, timeout_seconds)`.*
`python3 -I /tw-payload` in the task's sandbox, the source being the payload (at most 24 KiB;
the check counts bytes, not characters), 1 to 60 s (default 10), no network (there is none to give), no `$HOME`, the task's
grants and workspace only. The result is `exit code / how it ended`, then stdout and stderr each in
its own frame (`agent.untrusted`, now with a per-frame limit of 5 KiB so that both fit the 16 KiB
tool result), and the model is told when a stream was cut. (4) *`show_ui(spec, placement, code)`.*
`code` is a list of `{name, source}` (`tumbleweed.tools.package.CodeModule`, the type S23 stores, so
a tool that works here saves unchanged: at most 16 modules, 48 KiB each, 96 KiB in all). Every
`sandbox` handler must name a module that is present, or `show_ui` returns that as a problem and
shows nothing. The shell never compiles, imports or evaluates the source (I1): it is text that goes
into an argument. `MAX_TOOL_INPUT_BYTES` stays 64 KiB (#139's first box): spec and code share it, a
tool that does not fit is told "too large", and the model's output budget was the real bound
anyway; a larger limit for `show_ui` is a decision for when a real tool hits it. (5) *Running a
handler.* `HandlerRuns` (`tumbleweed.agent.handler_runs`, no GTK) is the instance's `SandboxSink`.
An event is **coalesced and debounced**: the handler's `debounce_ms`, never less than 200 ms for a
`change` event (the floor `docs/ui-spec.md` section 9 promised for sliders; entries and spins
fire per edit too, so all `change` events get it); events of one handler inside the window collapse
into one call with the newest inputs. **One run per instance is in flight**; a handler that becomes
due meanwhile waits as the newest inputs of its own name (at most one waiting per handler), so for
`H` handlers a burst of any size gives at most `1 + H` runs. Each run asks the broker for
`run_in_sandbox` in the instance's task with a fresh `RunId` (so a `once` grant, which is one reply's
(D26 (2)), does not apply to a handler run, and the picker is the way to give a tool a file: a task
grant), wall and CPU limits of 20 s, 64 KiB of output; memory, file size, tmpfs and pids are the
broker's. The result is applied on the main thread with `store.patch(values, origin=SANDBOX,
only=handler.outputs)`: an output the handler did not declare, a value of the wrong type, a value
that breaks a bound or the state budget, or anything but an object, refuses the whole result and
nothing is applied; a patch never fires a handler. Failure and refusal (limits, a grant that has
gone, a task cap) are one plain line of ours on the card, chosen from a closed set, never the
sandbox's text and never a path. An instance that is inert (its task ended) neither starts runs nor
applies a result that arrives; closing an instance cancels its timers. Every wait is bounded: the
broker link gives up at the run's wall time plus its setup allowance. (6) *Grants and taint.* A run
is the current task's, so the broker owns taint as in D26: reading granted files taints the task `fs`
and a run that reached the network (none can: S22) stays refused. The run's `trigger` stays `model`
until S24, because only tool grants look at it. (7) *Outputs.* The sandbox's `/workspace` is the
task's workspace, bound by the descriptor the broker verified; code writes its files there and
returns `{"path": <workspace-relative name>}` as the value of an `image` output (an `ImageRef`, whose
path `validate_patch` checks). The image is then read by the existing `BrokerImageResolver`
(`read_workspace_file`, which opens without following a symlink: I11), so a symlink code plants
is refused. The wire carries 512 KiB: the photo tool's module downsizes to fit (#154 stays open).
(8) *What the model sees.* Only `run_code`'s result, framed. A handler's stdout and stderr never
reach the model: a handler runs when the user acts, outside a reply, and a feed of sandbox text
into the model would be a new channel of injection with no request of the model behind it; the
model learns what happened to a tool from the state (`patch_state` has no reader yet) or from an
`agent` handler. S24 may add a bounded, framed "last error" for the model to read. (9) *#86.* The
broker names the grant that could not be mounted (its `GrantId`, which is the broker's and not a
path) in the refusal, and the card says which grant failed, so the user can grant again; the model
reads a path back from nothing. **Folded in.** #56 (the loader, tested with modules named `os`,
`subprocess`, `builtins` and `json`); #86 as above; #79 `noexec`/`IOCTL_DEV`: decided against for
now (a native file code writes is confined by the same mounts, Landlock and seccomp as the
interpreter that wrote it, so `noexec` buys nothing against code that is already running and breaks
legitimate helpers, and `/dev` holds the six harmless nodes with no terminal to inject into), the
boxes left open with that argument; #139 first box decided above; #157 does not apply (S20 reads no
stored task id: an instance's task comes from the broker's own answer). **Tests.** A real daemon
and the real sandbox under the `linux` marker; the user is `ScriptedPrompts` or the real prompt with
a fake picker at the `FilePicker` Protocol, never a hook in `src/`. The mutants that remove each
check (undeclared output, only-outputs, the loader's isolation, the debounce, one in flight, the
sandbox policy under `run_code`) are run and listed in the PR. **Consequences.** A handler's input
(state as JSON) and code share one payload of at most 255 KiB (and the model's 64 KiB tool input
bounds the code), so a tool with a large table as input cannot run; state that big is a reason for
an agent handler or a file in the workspace. Each run pays one Python
start in the sandbox (about 50 ms with Pillow imported) on top of the launcher's. *Code that the user allowed once.* A
`once` grant is bound to a reply's run and spent by a read or listing of the model's (D26 (2));
every code run has a run of its own, so `run_code` and handlers see only `task` grants. The result
of `request_access` says so when the user chose once, the system prompt says it, and with a once grant a
handler's run goes ahead without the mount (the broker does not refuse it), so the card shows
whatever the tool's code writes, for example the photo tool's "Could not open that photo." *The disk.* Code can now write the task's workspace:
the per-file limit holds, a total per task does not (#74): S20 makes that gap reachable by the model,
and a per-task byte budget or quota is its fix, which S21 owns (it owns the workspaces' btrfs
subvolumes and snapshots); S27 has none. A name that is new each
time (the photo tool's) grows the workspace by one file per run. *The run cap.* Every handler run
counts against the task's 1,000 runs, so a long, steady drag of a slider can use them up (the card
then says the task has used its runs, and `run_code` says the same): a count that skips runs that
never start, or a cap per window, is for when it is seen. *A cancelled run.* Closing or ending an
instance cancels the wait for its run in flight; the broker has no request to stop the run, so it
holds one of its run slots for at most its wall time. *S24.* The command, the payload and the
reading of the shim's line are `tumbleweed.sandbox.handler_protocol`, which the broker may import:
a run of a stored tool's code (I8) is built there, from the broker's own store. *Inputs of a
waiting run* are those of the event, not of the moment it starts.

## D28 — Snapshots and undo: a snapshot per write-enabled run, recorded with the run's authorisation, copy/btrfs/noop backends, undo that snapshots first and that a run cannot disable (2026-11-13, accepted)

**Context.** S20 let model-written code run. The write gate (D17/S16) kept it from writing the user's
files. S21 lifts it, under I13: nothing writes without a way back. **Decision.** (1) *Write grants.*
`fs.write` is requested by the model (`request_access kind=write`, a path) and decided by the user in
the ordinary trusted prompt; it is offered for the **task scope only** (`once` is spent by a read and
never reaches code; `tool` is S24's), it implies reading (it covers reads below it), the deny rules
apply to it as to a read (including a stored grant that now overlaps them), and it taints the task
`fs`. There is no way to a write grant that does not go through the user's decision: the picker stays
read-only. `WriteGateClosed` and `SkipReason.WRITE_GATE` are gone. (2) *Disjoint mounts (#74).* A run
mounts the outermost grants: a read grant at or inside a write grant is merged into it (the program
gets what the write grant gave there, which includes reading); a write grant inside a read grant
**refuses the run** (`invalid_request`): mounting the outer one writable would exceed what was granted,
mounting it read-only would take away the inner write. Such a pair is also **refused when the grant is
asked for** (before anyone is prompted, and again after a picker), in either order, so the user is never
asked for a grant that would make every later run refuse; the same place twice is fine. A run may write
at most 16 places (`MAX_TARGETS`): more refuses it before anything is saved. (3) *What is snapshotted,
and when.* The writable paths of one run: the outer write mounts, taken from the very descriptors the
run will mount (opened by identity, no symlink followed). The snapshot is taken after the grants are
opened and before the policy is built; its record (`SnapshotRecord`: `SnapshotId`, kind, task, run,
time, per path the `StoredPath` identity, backend, files, bytes) is inserted in the **same
transaction** as the run's `sandbox_run` authorisation and the audit entry `snapshot_taken` (written
first). So a run that can write starts only after its snapshot is recorded. A snapshot taken for a run
that then does not start (a grant changed, the user's answer, a cancellation, any error) has no record;
its id is held in `_inflight` from before its copy exists until the record is, and its copy is deleted
at once in the background (`snapshot_deleted`, `discarded`) and, if that fails, as an orphan at the next
sweep. The sweep decides per name, synchronously, with no `await` between the check and the delete
being submitted, that the id is not in flight and has **no row at all** (a raw `SELECT`: a record this
version cannot read still owns its copy); making room and the sweep take one lock. (4) *Backends*
(`SnapshotBackend` Protocol, tried per path in order). `BtrfsBackend`: a read-only subvolume snapshot
of the subvolume the folder is in, in the dedicated subvolume `SnapshotSettings.btrfs_directory`,
when the folder and that directory are both on btrfs (`f_type`, not `f_fsid`, which btrfs makes differ
per subvolume), the target is a directory, it holds no nested subvolume (a snapshot would leave it out,
and an undo would then delete its files: found by inode 256 while walking, fail closed: the walk goes 64 levels, so a deeper tree is never saved by
btrfs either, and a restore walks at most 64 levels of saved tree) and `btrfs`
works; run as an argv list on `/proc/self/fd/N` paths so nothing is looked up twice; the saved folder
is found again by walking names with `O_NOFOLLOW` and by its inode number, which a snapshot keeps. A
snapshot the tool cannot make (another btrfs, no permission) or a nested subvolume **falls through to
the copy and is audited** (`snapshot_fallback`); a timeout does not. Deleting a subvolume that is gone
succeeds, and `<id>-<n>` subvolumes with no record are swept like copies. **Accepted v1 risk:** a btrfs
snapshot is of the *whole enclosing subvolume* (all of `/home`, say), so for the retention period the
store holds files outside the granted folder and files the user deletes meanwhile; the store is on the
deny list and unreadable to sandboxes, and the S27 layout decides whether the user's data should be
split into subvolumes to narrow this. `CopyBackend`: a copy (a reflink via `FICLONE` where there is
one) in `broker/snapshots/<id>/<n>` with a `<n>.meta` file. **One budget for the whole run** (1 GiB of
*allocated* bytes (`st_blocks`), 100,000 entries, depth 64; each configurable): a file is counted before
it is copied and again chunk by chunk if it grows, so a sparse file costs what it holds and is copied
sparse-aware (`SEEK_DATA`/`SEEK_HOLE`), and a tree over a cap fails closed before the run. **What a run
leaves behind cannot stop its own undo:** a FIFO, socket or device is *recorded, never opened* (place,
kind, mode, in `.meta`): a restore removes one the saved state lacked, keeps one of the saved kind,
recreates a FIFO and reports a socket or device it cannot recreate as skipped; a directory or file of
ours with mode 000 is made readable through an `O_PATH` descriptor checked against what `lstat` saw
for the copy and its mode put back at once, the true mode kept in `.meta`. Hard links are saved as
separate files; owners and xattrs are not saved. `NoopBackend` takes nothing and says `unsupported`
(the only backend with `mode = noop`). Every walk checks a monotonic deadline itself, so a thread the
broker gave up on ends by itself. (5) *No undo (I13's other branch).* If no backend can save a path (or
the store is full of what must be kept, (7)), the broker audits `snapshot_refused` and asks, in a
**trusted prompt of the same kind** (`GrantPrompt.no_undo`, wire `NoUndoAccess`, a card that names the
places and the cause in our words and has no model text), whether this run may go ahead with no undo.
The only scope offered is `once`; any other answer, a denial, a timeout or a failing prompt refuses the
run (`no_undo`). The acceptance is of that run only and is never kept: the next run asks again; it is
recorded (`no_undo` snapshot record with the paths, audit `no_undo_accepted`) so that
`undo_last_change` can say that run cannot be undone. It counts against the prompt rate limit like any
prompt (I5), and a run refused for that says the user was not asked. Tests use a fake user at the
`PromptInterface` Protocol, never a hook in `src/`. (6) *Undo.* `undo_last_change(task)` (model tool)
undoes the current task's newest `run` snapshot that is neither undone nor superseded **and only while
the task still holds an applicable `fs.write` grant that covers every place it changed**: after the user
revokes or lets it expire the model cannot touch those files, and is told to ask the user. The chrome's
list (`list_snapshots`, `undo_snapshot`; **no model tool reaches them**, and like the tool store's
requests they are served to any connection of the user: a same-uid process is outside the threat model)
shows the newest 30 across tasks with an Undo button each, an undo of an undo included, and says in
plain text of ours that undo puts the files back as they were before that change *including over
edits made since*, and that the undo itself can be undone. **One undo at a time in the whole broker**:
the user's waits (90 s) for another, the model's is refused `busy` (audited). An undo and a run on the
same places do not overlap: a run whose write mounts overlap an undo in progress is refused (`busy`), and a write run on places
another live write run (of any task) is writing waits for it, up to `write_run_wait` (20 s), then is
refused `busy` (J7: two runs on one folder would each snapshot what the other is changing),
and a live write run that overlaps the places of the **user's** undo is *stopped* (the broker's own stop
path, its flow cancelled; its caller is told so) before the restore, while the **model's** undo is
refused (`busy`), so the model can never hold the user's undo off. In order: refuse a no-undo,
already-undone or superseded record; open every target by its stored identity with the deny rules (a
target that is gone, replaced or now protected refuses the whole undo, nothing done: `unsafe`,
`denied`); **snapshot what is there now** (kind `undo`, recorded and audited); restore through
descriptors; mark the snapshot undone, and later runs inside the same places superseded. **What an
undo overtakes (J5):** for each later `run` snapshot of any task that overlaps the places being
undone, if every place of it lies inside or equals one of them it is *superseded* (its changes are
inside what this undo puts back: it is no longer undone one by one, is shown so in the list and is never
what `undo_last_change` picks, so a later undo cannot bring the first run's changes back and a hostile
task cannot bury a change under cheap runs); if it goes wider, or is only partly inside, the undo is
**refused** (`not_undoable`, "a later change to that folder must be undone first") before anything is
done, because putting the narrow run back would take away what the wider one changed outside it; the
user undoes the wider runs in order. The undo of an undo (the safety copy, `undoes` set) also gives the
marks back (J4): the run it undid is undoable again and what it superseded no longer is superseded
(`superseded_by`). **A later run done with no undo never blocks an older undo (K1):** nothing could put
its changes back, and what the undo overwrites of it is gone either way; if it lies inside the places it
is superseded as above, otherwise the undo goes ahead. The list shows a snapshot whose undo would be
refused because of a wider later run as *not undoable for now* (`blocked`, with our reason text). **What
holds about the marks (K3, L2; narrowed to what is true):** each undo keeps, with its safety snapshot, the
*net* list of marks it changed (what it undid, what it superseded, and the inverse of what the undo it
undid had changed, a mark set and cleared being no change), so undo, redo, undo of the same places
leaves the first run undone and the later one superseded, and a chain of redo/undo cycles *does* grow
the list by one mark for each safety copy it made (M3: measured through the service, 112 bytes a cycle,
until the share's count cap evicts the oldest; with a large count cap it would reach 200). So a plan
over 200 net changes first drops the marks of copies that are gone, then those of older *safety*
copies (they decide only what the list shows for them; the files come from the copies themselves),
never the marks of runs, so a chain never ends in a refusal no undo lifts (a service test runs 24
cycles with the cap at 6). More than 100 runs to supersede, or more than 200 run marks, refuses the
undo before any file is touched. **What does not hold in general:** a redo over later undos, or
interleaved chains over overlapping places, can leave the *list* showing a run live or undone that the
files say otherwise; no data is lost (the safety copies hold every state and each is reachable from the
list within retention) and every refusal can be lifted by user undos from the list (undo copies never
block an undo, only a later live wider run with a snapshot does). The invariant that matters for
safety is held by a rule, not by the marks: **the model's undo never restores a change the user
undid** because `undo_last_change` is refused (`not_undoable`, audit `user_undid_since`; the fixed,
model-facing text is "the user has undone a change to those places since that run; the user can undo
it from the undo list") while any safety copy made for a *user's* undo, **including one the user has
since undone (a redo)**, is newer than the run's snapshot and overlaps its places (the model's own
undos do not block each other: it may step back run by run). The check is deliberately blunt: a redo
does not lift it, only a newer run does (its snapshot is newer than the copy), because telling "the pre-
state holds what the user undid" from "it does not" needs the whole mark state per copy (the polish
issue); relaxing it for redone copies was not argued safe, so it stays. A
full "the marks equal the files after every step" for arbitrary user chains is filed for the polish
issue (each safety copy would store the whole mark state of the places it covers). "Most recent" is by
a monotonic sequence (`seq`), not the clock. **If the safety snapshot cannot be taken** (a cap, depth,
I/O, the store full), the model's undo is refused and points the user to the list; the *chrome's* undo
asks the user, in a trusted prompt of the no-undo kind (purpose `undo`, once scope: "undo without being
able to undo this undo?"); a no refuses it; a yes does it and says `safety: none`. A restore makes the
folder **exactly** what it was: new files and folders are removed (iteratively, however deep: two descriptors and a stack of
(`st_dev`, `st_ino`), coming back up through `..` only after its identity matches the directory it
came from, bounded by the deadline alone, so a run cannot nest a tree its own undo cannot remove), deleted or changed ones are written back (content compared by reading, never by
size and times a program can set), links, FIFOs, modes and times restored. It never follows a link: a
symlink where the copy has a directory is replaced, a file is written to a new name and renamed over
the old one, directories are opened with `O_NOFOLLOW` and compared with `lstat`; a granted file is
rewritten in place through the verified descriptor (Linux; elsewhere the undo is refused before
anything is done). Edits made by the user in those places **after** the run are reverted too: the
tool's description, the system prompt (v5) and the panel say so, and the safety snapshot keeps them. A
restore that fails part way is rolled back from the safety snapshot and the answer says whether that
worked (`failed`); the restore thread ends by its own deadline before the rollback runs. If the files
were put back but the record of it cannot be written, the answer says the files were put back. (7)
*Retention and making room.* A snapshot is deleted at the sweep when it is past 7 days. The count (100) and
size (8 GiB of copies) caps are enforced when **room is needed** for a new snapshot of task T, and
**each task has a share of the store** (J1; replaces the first round's tiers, which one busy task could
fill for everybody): `max(10, max_snapshots // 4)` snapshots (never more than the cap) and a quarter of
the store's bytes, **but at least three snapshots' worth** (`3 * max_bytes`, K2), configurable (a
smaller explicit byte share is clamped up to one snapshot); a safety snapshot counts against the task
whose run it undoes.
Room for T's new snapshot is made in this order: (1) snapshots already undone or superseded, and any past
retention, of any task; (2) while T is at its share, T's *own* snapshots that are not anchors, oldest
first, and if T is still at its share, `STORE_FULL` for T alone (the no-undo prompt for a run; the
chrome prompt or the model's refusal for an undo's safety copy); (3) while the store is full, any task's
non-anchors, oldest first, and only then `STORE_FULL`. An **anchor** is, per task and per place, its
oldest not-undone run (the state before the task first touched that place), its newest not-undone
run (what `undo_last_change` needs) and, per place, its **newest** not-undone safety snapshot (the
user's latest edits from before an undo; **trade-off (K2):** an *older* safety copy is not an anchor,
so under pressure the edits the user had made before an earlier undo can now be evicted, which reverses
round 1's stated reason for anchoring every safety copy and is what lets run/undo loops go on);
anchors, a snapshot being undone and one being taken are never deleted to make room, and only age
(the sweep) removes an anchor. **The invariant (K2), tested at the default ratios:** one task doing
repeated runs, or run/undo cycles, on *one* place of any size up to `max_bytes` never gets `STORE_FULL`
from its own share, the safety copy of its undo included. The arithmetic: such a task keeps at most
three anchors (its oldest run, its newest safety copy and the run being made), so the share is
`3 * max_bytes`; the anchor the new snapshot is about to replace (the task's newest run for a run, the
newest safety copy of those places for an undo) is left out of the share check but is **not deleted
before the new record lands** (a failed snapshot followed by "no undo" must not lose the previous run's
undo), so the share is overshot by at most one snapshot; what the new snapshot will take is estimated
from the task's last snapshot of the same places, never more than `max_bytes` (the estimate feeds the
share check only; the store-wide check counts the incoming copy as `max_bytes`, L3, so the store cap is
soft only by the copies in flight, `max_concurrent_runs`, never by a bad estimate); the record being
undone is left out of the share like the anchor being replaced (L4), so the user's undo of a middle run
of a place near the cap is not asked about. The share is overshot by at most one snapshot, never
cumulatively Several big places per
task, or several big tasks together, can still reach `STORE_FULL`: that goes to the trusted prompt. The
bound: a task holds at most one snapshot over its share (3 GiB by default of the 8 GiB store, so two big
tasks and a part of a third), and a task's own middle snapshots go first, so a busy task's handler runs stay quiet, one
task cannot starve another of undo, a task's churn cannot evict the state before it first touched a
place, and a snapshot in the middle may be gone (undoing it is then refused: it is no longer listed). **The model cannot make the user lose edits (L1), and this costs no run its room (M1).** A safety copy
made for the *model's* undo may hold edits the user made after the run and has no other way to, so it is
**pinned**: every not-undone one is an anchor, only age or the user's own undo of it removes it, and no
run, churn or other undo evicts, spends or supersedes it. Pinned copies live in a **broker-wide pin
pool outside every task's share**: the share check (bytes and count) ignores them, so no later change
of place sizes, and no number of tasks the model starts itself, can make a run `STORE_FULL` because of
a pin; the store-wide check counts them (they are on disk). The pool is `store_max_bytes // 8` bytes
and `max_snapshots // 10` copies (1 GiB and 10 by default). Arithmetic: a task's run needs at most 3
units of `max_bytes` (the oldest run, the user's newest safety copy, the run being made), so the share
is 3m; two such tasks (6m), the pool (m) and one snapshot in flight (m) are the 8m of the default store.
A third big task meets the documented cross-task bound as before (3 GiB shares of an 8 GiB store); pins
add nothing to what a *task* can hold, they take the store's last eighth, so the bound moves from "two
tasks and a part of a third" to "two tasks, the pool and a part of the third". The model's undo is
**refused** ("ask the user to undo it from the undo list", audit reason `pin_pool`) when its copy does
not fit the pool, checked before the copy from the run's snapshot and again with the copy's actual size,
before any file is touched (a copy that does not fit is deleted). The pool is shared: one task's model
can use all of it, which only limits other tasks' *model* undos; the user's list never pins and never
refuses for this. A user's undo of a pinned copy spends it and gives its place back. **How many model
undos fit in all, by place size s at the defaults (cap m):** `min(10, floor(m / s))`: 1 at s = m, 2 at
m/2, 4 at m/4, 10 from m/10 down. (Round 4's per-task reservation, `(3m/s) - 3`, is gone: it was sized
from the place at undo time and could not know how it would grow.) A model run/undo loop ends in the
model's own refusal, never in a `STORE_FULL` prompt (tests: the place grows after pins; three tasks pin
and a fourth runs; pins outside a two-snapshot share; the pool counted store-wide; churn of other tasks
cannot evict a pin). A safety snapshot is protected only while its undo runs. The count cap is soft by up to the
number of runs in flight (`max_concurrent_runs`). The sweep also enforces the size cap against undone
and superseded snapshots (a lowered cap) and deletes copies no row names. Everything is configurable
(`SnapshotSettings`) and every deletion audited (`snapshot_deleted`: `age`, `count`, `size`,
`discarded`, `orphan`; a deletion that failed is audited `failed` and the record kept: a non-root
broker needs the btrfs mount option `user_subvol_rm_allowed` to delete a subvolume, or the store stays
full and says so). Names read back from a `.meta` file must be single path components. (8) *Deny entries.* The copy store
is inside the broker's data directory (already denied) and is named on its own
(`BrokerConfig.snapshots_directory`); the btrfs subvolume is a deny entry through `deny_context`; a
grant request for either is refused (tests). (9) *The disk box (#74).* A task's workspace may hold
`workspace_max_bytes` (512 MiB of disk use, `st_blocks`) and `workspace_max_files` (50,000 entries):
before each run the broker walks the workspace through descriptors (no link followed, bounded, with
a deadline) and refuses a run while it holds more or is nested deeper than 64 (`workspace_full`: the
task's own code made it, and a new task starts clean). One run can pass the budget by what it writes in
its wall time; the next is refused; a quota would stop it in the middle but needs a subvolume per
workspace, which S27 may add. The `..` climb of a removal has one residual case: a process outside the sandbox (same uid, outside the
threat model) that moves the directory being emptied to outside the target gets its contents deleted at
the new place before the identity check on the way up notices; overlapping runs are stopped or refused
during an undo, so a sandbox cannot do it. A write run waiting for another holds a run slot for up to
`write_run_wait` (20 s): the slots are 4 and the wait is short, so it is documented, not avoided.
(10) *Audit (#82).* S21 adds `snapshot_taken`, `snapshot_fallback`,
`snapshot_refused`, `no_undo_accepted`, `undo` (a `busy` refusal included) and `snapshot_deleted`. The
log is still append-only, not fsynced and not tamper evident; the snapshot entry precedes the run it
protects, so a crash can leave a copy without a record (swept as an orphan) but never a write run
without an entry. Rotation and tamper evidence are not needed by S21 and stay open on #82. (11) *The
model.* The `undo_last_change` result is our fixed text with counts, nothing a file contained, so it
carries nothing untrusted to frame; a refusal is the broker's fixed text. The system prompt becomes v5.
`request_access` gains `kind=write`. **Waits:** a write run's caller waits for the broker's setup, its
snapshot and, if none can be saved, the user's answer (`RUN_SETUP_WAIT`), an undo's caller for the
lock, the stop, two snapshots and a prompt (`UNDO_WAIT`); each prompt counts its wait to be shown
as well as the user's time since D37 (#145); the agent, the client and the IPC handler
timeout derive from those constants, and a test checks the relation. (12) *#157.* S21 reads no stored
task id (the chrome list shows no task), so `HIDDEN_TASK` does not apply. **Tests.** A real daemon with
a fake sandbox that writes files (every acceptance item over IPC), the real sandbox under `linux` (a
write run and its undo), the btrfs backend with a fake tool everywhere (nested subvolumes, fallbacks,
missing subvolumes, orphans) and against a loopback btrfs under `btrfs` (S27's VM covers it end to end),
each reviewer probe as a regression test, swap-between-`lstat`-and-`open` hooks for every I11 guard, and
mutants for each check listed in the PR. **Consequences.** Every run of a task that holds a write grant
takes a snapshot, a handler run included: a copy of up to 1 GiB per slider event is slow where there
is no btrfs or reflink (the retention and size caps bound the disk, and step 2 of (7) keeps one task's
churn from costing another's undo); a later step may skip a snapshot when nothing changed since the
last. A write grant is not the same as the user having looked at what the code will do: the prompt
names the place, and undo is the net. Not done and listed for the polish issue: `sandbox_run.mounted`
does not list read grants merged into a write mount.

## D29 — Network grants: a netns of the sandbox's own, slirp4netns attached before the program can run, fail closed, and the I12 rules where they already were (2026-11-14, accepted)

**Context.** S16 to S19 made `net.full` a capability the user can grant and the broker can record,
and made taint sticky. S22 makes a run that holds the grant actually have a network. **What was
already enforced** (verified before S22, not changed by it): a task's taint is sticky and
exclusive (`TaskState`), issuing a grant adds it, `decide` and `issue_grant` refuse a conflicting
grant before any prompt (`TaintConflict`), `_request_pick` refuses a net-tainted task before it
asks, `select_grants` withholds a conflicting grant from a run (`TAINT_CONFLICT`), `start_task`
copies taint unless `fresh_context`, and the agent keeps only a context set that follows the same
chain (D26). What did not exist: the sandbox never had any network (`--unshare-all`, nothing
attached).

**Decision.** (1) *Namespace.* Every run gets its own network namespace: `--unshare-net` is
explicit in the argument list as well as part of `--unshare-all`, and `--share-net` appears in no
string of the package (a test reads the syntax tree). A run without `net.full` has only `lo`, no
route and no resolver file.

(2) *`net.full` runs.* The broker sets `SandboxPolicy.network` when a `NetFull` grant applies to
the run (`select_grants`, so expiry, scope, task ending and the taint rule all apply). The
launcher then starts bwrap with `--info-fd` and `--block-fd`, reads the child's PID and namespace
ids, opens the child's network namespace once and **refuses unless its inode is the one bwrap
reported and is not the launcher's own**. With `--share-net` real bwrap reports no `net-namespace`
at all, so the missing case is the live one; the check is tested with a stub slirp4netns that must
never be started and one that says ready (the program must not run), and as a unit. slirp4netns is
started as `--configure --disable-host-loopback --enable-sandbox --enable-seccomp --ready-fd
--exit-fd <pid> tap0` with an empty environment (a test reads it) and is given the PID, not the
descriptor: its `--netns-type=path` fails in `--enable-sandbox` (`setegid(0)`, measured), so
identity is bound instead by the pidfd (alive, so the number is not reaped or reused) and a second
comparison of the namespace's inode just before it starts (the rest of the window, slirp4netns's
own open of `/proc/PID` a few milliseconds later, fails closed: it first joins the owner of the
namespace checked above, and the network namespace of any other process is owned by another user
namespace, which `setns` refuses with EPERM; the pidfd is kept for killing only once the check has
passed, so a reused number never gets a signal from us). Only when it has said ready is the
program released, and a test with a slirp4netns that is half a second slow proves the program
waits (the mutants that release early fail it).

(3) *The hold.* bwrap blocks the sandbox's init after its setup and privilege drop and before it
execs, on `--block-fd`, **and also lets go at end-of-file**, so that alone is not a gate: a
launcher that crashed, was killed or gave up would start the program. The in-sandbox helper
(`tumbleweed-sandbox-exec`) therefore also reads one byte from its own pipe (`--go-fd`) before it
execs and treats anything but `1` (end-of-file included, and silence for 30 s) as a refusal; a
policy with a network and no go descriptor is refused when the command is built. The launcher
writes `1` to both only after slirp4netns is ready. On every other path it closes both
(end-of-file: the program never starts) and kills the held init through a **pidfd**, which names
that process whatever happened to its number (an earlier version did `killpg` on bwrap's pid,
which reached nothing: bwrap is not a group leader, `--new-session` makes the *child* a session
leader). The kernel closing the launcher's descriptors when it is killed does the same, so a
killed broker never runs the program (tested with a real launcher process). Tests: the info
document stalled, bwrap ended, garbage, oversized or invalid UTF-8 info, a cancel during setup, a
launcher killed after the info document, a refusing helper with the init left alive.

(4) *Fail closed.* A missing `slirp4netns` binary, a tap that does not come up, a ready byte that
does not arrive, a namespace that is not the checked one, an info document that is not ours or any
timeout raises `SandboxNetworkError` (a `SandboxLaunchError`); the broker answers with one fixed
refusal ("the sandbox's network could not be set up; the program did not run") and audits
`network_unavailable`. bwrap's own failure during setup (a mount source gone) is a launch error
with bwrap's words, at once, not after the timeout. A run never falls back to no network or to the
host's.

(5) *Timeouts.* The setup is bounded by 10 s (`network.SETUP_SECONDS`, shortened in tests), the
info document by 4 KiB, slirp4netns's stderr by 4 KiB; reaping is `kill_and_reap`'s. The wall time
of a run does not include the setup (`SandboxResult.wall_time` starts after it, the limit always
did).

(6) *slirp4netns's confinement and limits.* Its own `--enable-sandbox` and `--enable-seccomp`, an
empty environment, no stdin, stdout to `/dev/null`, and `prlimit` of 1024 open files and 1 GiB of
address space (the program has 256 files itself; a test makes 200 connections at once and one
reads the limits from `/proc`). It is not in the run's cgroup scope (it is the broker's child):
CPU and memory beyond the address-space bound are not limited for it, which is recorded for the
polish issue. `--enable-sandbox` needs `setegid(0)` inside the target's user namespace, so a
`net.full` run maps the sandbox's user and group to 0 (`--uid 0 --gid 0`); with `--cap-drop ALL`,
`--disable-userns`, no capability of any kind (a test compares every capability set, `NoNewPrivs`
and `Seccomp` with a plain run) and the same Landlock, that is a name for the same unprivileged
user, and no run without `net.full` changes.

(7) *Two user namespaces.* `--disable-userns` moves the sandbox's init into a second user
namespace nested in the one bwrap made, which owns the network namespace. slirp4netns's default
(join the init's user namespace, then its netns) fails with EPERM for good once the init has moved
(on a host too: the `--userns-path` mutant fails the reach test there), so the launcher takes the
owner with `NS_GET_USERNS` on the network namespace and gives slirp4netns that descriptor as
`--userns-path`. Only the wait for the init to have moved into its own *mapped* namespace (before
it, `setegid(0)` fails) mattered in the container alone. `--disable-userns` stays.

(8) *Lifetime.* slirp4netns is killed and reaped in a `finally` on every path (normal exit,
timeout, output limit, cancellation, setup failure; tests), and its `--exit-fd` pipe ends it if
the broker is killed (a test kills a launcher process and looks for the child).

(9) *DNS.* slirp4netns answers at 10.0.2.3 **port 53** and forwards to the host's resolver; where
that is a loopback stub (systemd-resolved's 127.0.0.53), the sandbox reaches that one port of the
host's loopback by this route and nothing else there. The sandbox gets `/etc/resolv.conf` with
only that nameserver as a read-only mount of a memfd (a test reads `mountinfo`), and Landlock lets
the program read that one file. A run without `net.full` has no `/etc/resolv.conf`. **No
certificate store is mounted** (new surface; a follow-up decides): HTTPS certificates cannot be
verified in a net sandbox and the system prompt tells the model so, and to tell the user.

(10) *What stays out of reach, and what does not.* The host's loopback: the sandbox's `127.0.0.1`
is its own `lo`, and the gateway 10.0.2.2, which slirp4netns maps to the host's loopback, is
refused by `--disable-host-loopback` for TCP and UDP (tests that fail on the mutant without it);
other ports of 10.0.2.3 are refused too. The host's abstract unix sockets: a network namespace
owns its abstract namespace, seccomp refuses `AF_UNIX` sockets as well (S15), and a test proves
the namespace alone. Host path sockets are not in the sandbox's mount tree. **Not kept out,
because `net.full` means it:** any address the host can reach, including its LAN, the host's own
non-loopback addresses and the services bound to them (what the acceptance test uses),
**link-local ranges such as a cloud metadata address (169.254.0.0/16)** and the other end of a
VPN. slirp4netns has no egress filter beyond the host-loopback flag, so this is by design for v1,
the prompt says so, and host-scoped egress (an allowlist through a filtering proxy) is #31,
post-v1.

(11) *Taint in the broker.* Unchanged rules, completed: the refusal text says "call start_task
with fresh_context=true"; both orders (files then network, network then files) are tested
including after the first grant expired, was revoked or was a used `once` grant, with the prompt
interface never asked and the fixed text checked on the read, write and picker paths. A run that
holds `net.full` mounts no grant and no input: `run_in_sandbox` refuses the combination
(`net_with_files`) even if a selection said otherwise, and `SandboxPolicy` refuses it too, so
S25's composition cannot make it.

(12) *The prompt.* A network card says, in plain-text labels, that the assistant's code would be
able to reach any server the computer can reach, other machines on the network and the programs on
this computer that accept connections, that nothing it reads or sends is checked, that while the
network is allowed it gets no files, and that a task that has seen files cannot be given the
network.

(13) *Model context.* A net-tainted task's context holds no turn of an fs-tainted one: the context
set only grows along non-fresh starts, taint only grows along the same chain, so every ancestor of
a net-tainted task is at most net-tainted. After a restart the context is the head task alone (D26
(3)); **#157 amends D26 (3):** a restore whose newest tagged message is a hidden reply (the user
started a fresh task in it) now starts with no head and an empty context set instead of reviving
the old task, so the user's fresh start survives a restart and none of the old task's turns is
visible. The test runs on real stored history.

(14) *The model.* `run_code`'s and `request_access`'s descriptions and the UI spec's
sandbox-handler paragraph say a network exists only for a task that was granted it and that such a
task sees no granted files; the system prompt becomes v6 and tells the model HTTPS certificates
cannot be verified.

**Folded in.** #80 (`TaskId` through the transcript) was done in S19 (`TranscriptMessage.task`,
`ContextTurn.task`, stored `task_id`) and is ticked; #157's "a restart can undo a fresh start" is
fixed as in (13); #31 stays post-v1 as in (10). **Consequences.** A `net.full` run takes a few
tens of milliseconds more to start; each needs a `/dev/net/tun` the user can open (ARCHITECTURE
section 11) and slirp4netns installed, and where either is missing the run is refused, not
weakened. The model can still exfiltrate what a net-tainted task saw (the user's words and what it
fetched) to any host: that is what the grant is, and the prompt says so.

## D30 — Save, reuse, refine: a stored tool runs from the broker's own copy, the broker opens it into a task and names its instance, and a tool grant is applied only where the broker can verify the binding (2026-11-14, accepted)

**Context.** S24 is where a generated tool becomes the user's. What S16 to S23 already gave: the
`tool` grant scope as data (`grants.ToolGrant`, `ToolBinding`, `RunContext`), its application and
its taint accounting in `policy.select_grants`/`issue_grant`/`_scopes_for`, persistence of tool
grants (`BrokerStore.insert_grant(grant, None)`, `tool_grants()`, which `_grants_for` already merges
into every decision), the tool store with immutable versions, `ToolRecord.taint` (the taint a
decision must read, D19 (8)), `BrokerService.save_tool` and the tool IPC requests (list, show,
export, import), the closed audit entries for saves, the handler shim and its trusted side in
`sandbox.handler_protocol` (D27, written so the broker can build a run from stored code), the
`GrantPrompt.tool` field and `ShowPrompt.tool`. What did not exist: any request that carries a
run's trigger or tool binding (#87: the broker hard-codes `RunTrigger.MODEL` and no binding in all
six places it builds a `RunContext`), any IPC request that saves or opens a tool, the `tool` scope
on the wire, a way to list or revoke a tool grant, and the model's four tools.

**Decision.** (1) *The wire carries an origin.* `RunInSandbox`, `RequestGrant`, `ReadFile` and
`ListDir` get one optional field, `origin: RunOrigin` (default: trigger `model`, no binding), made
of `trigger` (`model` or `user_event`; `state_patch` and `connection` are S25's) and `binding`
(`instance`, `tool`, `content_hash`: the broker's `ToolBinding`). A `user_event` without a binding
is not a valid message. Everything the broker does with it goes through one function,
`_context(live, run, origin)`, which replaces the six hard-coded contexts.

(2) *How the broker tells a run is user-triggered (#87).* It cannot see a pointer; the shell is
trusted code (section 2) and the model has no way to write the field. So the claim is narrowed to
what only the shell's own event path can reach, and checked against what only the broker knows:
(a) the broker **mints the instance** of a stored tool: `open_tool` (below) answers with a fresh
`ToolInstanceId` and records `(task, instance) -> (tool, version, hash)`; the canvas shows the tool
under that ID and the shell sends it back. A binding is accepted only if the task holds that
instance and the instance maps to exactly that tool and hash, and the store still has that
version (a record read, then the blob verified by `ToolStore.open` when the code is built). A
forged binding (an ID the task never opened, another tool's ID, the right tool with another hash,
a tool that is not in the store, an instance of another task or connection) is refused
`invalid_request` ("the tool binding is not one this task opened") and audited as a refused run;
no grant is looked at. (b) `user_event` is accepted only on the **stored-code form**: a run whose
code the broker built itself (3). (c) The model's tools build `RunInSandbox`, `RequestGrant`,
`ReadFile` and `ListDir` with the default origin; no tool input model has a field for it, and a
tripwire test (AST, like I10's) fails if `user_event` or `RunOrigin(` appears in the agent's tools
or anywhere but `agent/code.py`'s handler executor and the shell's tool-access port. A model that
`patch_state`s or `show_ui`s on an instance never reaches either: a patch fires no handler (D24),
and `show_ui` makes an instance with **no binding** (no tool grant ever applies to a tool that was
not opened from the store). What this does not do: a compromised shell can claim `user_event` for
a tool the task opened. That is the trust boundary of section 2, unchanged, and no weaker than the
prompt's own (I2): the same process decides which button the user pressed.

(3) *I8: the broker runs its own copy.* A run with a binding does not carry code. `command` must be
`handler_command()` and the payload is the handler document with an **empty** `code` object; the
broker reads the stored package (`ToolStore.open`: blob hash, strict parse, index agreement),
requires `(module, function)` to be a `sandbox` handler the stored spec declares, and builds the
payload itself with `handler_payload(module, function, inputs, stored modules)`. A request that
brings code with a binding, a command that is not the shim's, or a handler the spec does not
declare is refused (`invalid_request`, `unsafe` for a package that fails its check). The sandbox
receives bytes the broker made from its store; a test replaces the sandbox with one that records
the payload and checks it is the stored source, not what the shell sent. Without a binding the
run is what it was (`run_code`, an unsaved tool's handlers: model code, no tool grants).

(4) *`open_tool` is a broker request, and it is where taint is decided.* `OpenTool(task, tool,
version?)` reads `ToolStore.open`, then checks `ToolRecord.taint` (never the package's claim)
against the task, before anything else and with no prompt: a version that is both fs and net (an
import whose claim has `net`, or a lineage that was both) is refused in every task; an fs version
in a net-tainted task is refused with the fixed text that says to call `start_task` with
`fresh_context=true`; a net version in an fs-tainted task is refused likewise (symmetric: I12 holds
in both orders); otherwise the task's taint becomes the merge, persisted and audited in one
transaction (`tool_opened`), and an fs version thereby makes a clean task fs-tainted. A refusal is
audited (`tool_open_refused`, closed reason). At most 32 instances are held per task (I9); the
oldest is forgotten, and a binding for a forgotten instance is refused. The answer carries the
instance, the summary and the package (canonical JSON, as `ToolShown`), which the agent parses
with `parse_package`; the hash in the summary is the broker's, and the broker re-verifies it on
every run.

(5) *`save_tool`, `revert_tool`, versions.* Saving is `SaveTool(task, draft, tool?)`: the draft is
the canonical JSON text of a `ToolDraft` (at most `MAX_PACKAGE_BYTES`), parsed again by the broker
with `parse_draft` (the agent also parses it first, so the model gets the problems back); the
taint is the broker's record of the task (D19 (9)); no prompt, since a saved version holds no
privilege (I8) and the store is bounded; at most 20 saves per task, so one reply cannot fill the
store (`busy`). Refining is a save with `tool` set: version = newest + 1, effective taint = the
task's plus the version refined (D19 (8)). **Revert is a new version, not a pointer**: `RevertTool(
task, tool, version)` saves a copy of that version's draft as the next version (`reverted_from` is
in the audit entry). A pointer would need a schema change, a non-linear `refines` and a rewrite of
the "newest is the one that is opened" rule that D19, `_taint_differs` and the search index rest on;
a copy keeps every version immutable and the lineage linear. Costs, accepted: version 1 is *not*
current again byte for byte (its hash differs, because the number is in the manifest), so a tool
grant on version 1 does not carry to the copy, and the user grants again; and the copy's taint never
gets cleaner than the lineage (D19 (8)). Reverting to the newest version is refused. The version
history is `ListToolVersions(tool)`: the summaries of up to 100 versions, a read like `ListTools`.
The #99 message: a refinement refused because the lineage is already both fs and net (an import
whose claim had `net`) says "this imported tool carries both file and network taint and cannot be
refined: save a new tool instead"; a refinement refused because the task's taint conflicts with
the lineage's says to start a task with `fresh_context=true`. Both are `denied`
(`ToolTaintConflictError`, tested at the wire).

(6) *Retrieval before generation, and what a task is told about the store.* `FindTools(task, query?,
limit, include_file_tools?)` is the model's search: top-k (`k` = 8), then the **model re-ranks** by
choosing among the framed results (the system prompt, v7, says to call `find_tools` before it writes a
tool of its own and to prefer a saved one that fits). There is no automatic injection of results into a
turn: a turn that never searched would put saved text in front of the model that the user did not ask
for, and a shell that is only chatting must not connect to the broker.

**Noninterference (I12).** For a task that is not fs-tainted after the call, the answer to
`find_tools`, `open_tool`, `revert_tool` and `save_tool` (with or without `refines`) is byte-identical
to the answer the same call would get from the same store with every fs-tainted version deleted. The
only exceptions are the accepted residuals listed here. (Round 1 found the first design leaked twice, a
clean task shown fs text and a count that was a prefix oracle; round 2 found the same class in the
ranking, in a tool's newest version and in writes; this is the property all of it is held to, and
`tests/broker/test_noninterference.py` runs one script against a store and the same store without its
fs versions, from a net task and from a clean task that stays clean, and demands equal answers.)

- *A task's view of a tool.* A lineage's taint never goes down (`ToolStore.save` adds the refined
  version's), so what a task may see of a tool, the versions whose taint is within its own, is a
  prefix of the lineage. A task sees a tool as **its newest version within that prefix**: that
  version's text is what `find_tools` matches and shows, `ToolOpened.newest` is that version, and
  `open_tool` with no version opens it. A tool with no version in the prefix does not exist for the
  task. A version that is both fs and net exists for nobody.
- *Ranking reads one tool at a time.* FTS only decided matches in the old design, but `bm25` ranked
  with statistics of the whole table, so a task could plant tools and read the order of tools it may
  not see. `find_tools` now matches and ranks in code on each visible version's own name, tags and
  text (`tools.query.match_score`: a prefix hit weighs 10 in the name, 5 in a tag, 2 in the
  description, summed over the query's words), then newest saved, then ID. FTS5 remains for the
  chrome's list and `tumbleweed-tools`, which are not the model's context.
- *What is said about the rest* is **one fixed sentence chosen by the task's taint alone** (never a
  count, never "none left out"); it says that tools and *newer versions of tools* may be hidden, and
  names the opt-in. A clean task that wants tools made in tasks that read files passes
  `include_file_tools=true`: that makes the task fs-tainted **whatever matches** (persisted and
  audited as `tool_search_tainted`, in one transaction, and the result says so only if it changed
  anything); it is refused for a task that has the network. `find_tools` is deliberately stricter than
  `open_tool` for net-tainted versions: a clean task never sees them in a search (it can open one whose
  ID it knows, which marks it as net), so that a search never forces a taint by accident.
- *`open_tool`.* With no version, the view's newest. With a version outside the view: a task that has
  the network gets **exactly the not-found answer** (same reason and text, whether the version is
  hidden, missing or nobody's; only the audit says why). That one text, for a net task only, tells
  it how to see more (PLAN: "start_task with fresh_context=true"): "No such saved version is visible in
  this task. Versions made in a task that read your files are not shown in a task that used the
  network; to see them, call start_task with fresh_context=true." (a clean task's text stays "no such
  tool or version"; the write refusals of a net task, hidden lineage or not found, use the same
  ideas: one fixed sentence each, pinned in the harness);
  a clean task may name it and is marked (fs or net) as before; a task that has read files and a net
  version is refused with the `fresh_context=true` text. A both-tainted version is not found for
  everyone. (A both-tainted lineage is an import whose claim had `net`: its tool ID is known only to
  the user, so "this imported tool cannot be refined" is no longer something a model can reach; the
  store still raises `ToolLineageBothError` with its own text, #99 (tested in `test_toolstore.py`),
  and the chrome has its own sentence for it. The `ToolTaintConflictError` to `denied` mapping is
  tested through the other conflict that remains reachable: a task that has read files refining a
  net lineage.) The chrome says its own sentences, never the model's: a tool of the user's own list
  that the conversation cannot open (it used the network) is not called "not stored", an import that
  claims both is explained without asking the broker, and "Make this the newest" says when it marked
  the conversation's task.
- *Writes into a lineage* (`save_tool` with `refines`, `revert_tool`): the new version's number and
  taint depend on all its versions, so a write into a lineage that holds a version the task may not see
  is gated first. A clean task takes the lineage's taint first (audited as `tool_write_tainted`,
  persisted), then the answer is given: it is fs-tainted after the call, so the property does not
  apply to it. A net task is **refused with one fixed sentence** when the lineage has versions it
  sees and versions it does not, and gets the not-found text when it sees none of it.
  **Two limits, kept apart (round 4).** (a) A task saves, refines and reverts at most
  `MAX_SAVES_PER_TASK` (20) times, as always: a per-task cap (I9), counted on success, not inherited.
  (b) **The bit budget**: every lineage write (`save_tool` with `refines`, `revert_tool`) made **while
  the task is net-tainted** is counted before the gate, whatever the answer (written, refused, already
  the newest, not found), so a zero answer costs what a one answer does; a context has
  `MAX_CONTEXT_BITS` (20) of them. A clean task's writes never count (the gate fs-taints it first, so
  it carries no bit), nor do new tools: ordinary use is never throttled by it. The budget lives **on a
  context root** that the broker records: a task started with `fresh_context` or with no previous is a
  new root, any other shares the root of the task it continues, live or ended, whatever the caller
  says its current task is. So every heir of one task, and a branch from an older ended task, share one
  count (`tasks.context_root`, the count on the root's row), persisted across end and resume. Only
  `fresh_context` starts a new budget, which drops the turns and, for a net task, needs the user's
  approval of the network again. Each limit has its own fixed busy text, which says which it was and,
  for the context, that `start_task` with `fresh_context=true` lifts it (adding no bit).
  **Accepted residual (a decision, not an oversight):** a net task learns at most one bit per counted
  attempt, "this tool has a version made in a task that read files", so **at most
  `MAX_CONTEXT_BITS` (20) bits per context root**. (Not strictly "per user approval of the network": a
  fresh root can become net-tainted by opening a net-tainted saved tool, which needs no prompt, and then
  has a budget of its own. The reach is small: a fresh clean task's search hides net tools, so the
  model must already know the tool's ID, and what it can then learn is the same one bit per attempt
  about a lineage it can already name.) The harness asserts that this bit is the only
  difference. `start_task(previous=E)` accepts an ended task of any owner (as it does for taint,
  #157), so a heir shares E's root and spends its budget: the same class as taint inheritance. The lineage is not forked: that would amend D19.
- *Other store-wide state (S4).* Names are not unique, so there is no "name taken" answer. The caps are
  global: **the store is full** (500 tools, 256 MiB of packages) and the per-tool 100 versions (covered
  by the gate above). A task not fs-tainted can learn one bit, "the store is full", which depends on
  how much fs-tainted tools take; it needs that many tools to have been saved and says nothing about
  what they contain. Accepted, with those capacities. Everything else an answer holds (the new tool's
  version 1, ids, times, hashes) is the task's own.

What the model sees of a result (`find_tools`, and `open_tool` with `source=true`) is data in a frame
(`agent.untrusted.framed`, a fresh random id per frame, the sentence that it is never an instruction),
with the author's words spelled out and cut; the id, version, short hash and taint of each result are
**our own words outside the frame**, numbered to match the frame's lines. The user's own list in the
chrome (`ListTools`) is not filtered: it is not the model's context.

(7) *The model's tools.* `save_tool(instance, name, description?, tags?, capabilities?, inputs?,
outputs?, refines?)` saves what is on the canvas: the canvas keeps each instance's spec and code
(`CanvasHost.source`), so the model does not resend them (and cannot save something other than
what the user sees). `find_tools(query?)`, `open_tool(tool, version?, placement?, source?)` (shows
the stored tool as the broker's instance, returns the state entries as `show_ui` does and, with
`source=true`, the spec and code framed and cut at 5 KiB each, so that both fit one 16 KiB result;
when either is cut the result says so and that the model must not refine from it, and to rebuild
the tool with `show_ui` instead), `revert_tool(tool, version)`. **`save_tool` saves only an instance
shown in the current task**: the canvas keeps the task of each instance (`InstanceSource.task`), and
a tool shown in an earlier task may hold what that task read, so saving it from a clean task would
store it under the clean task's taint (found in review: fs task, `start_task(fresh_context=true)`,
`save_tool`, open in a net task). The model is told to show it again in this task. IDs the model gives are
parsed as `ToolId`/`ToolVersion`, errors are fixed text for the model, and every wait is bounded
(the registry's timeout, the link's deadline). Voice needs nothing of its own: an utterance is
typed-equivalent chat text (I10), "open my photo tool" is a request to the model, which searches
and opens; nothing in the voice path can approve a prompt, and opening needs none.

(8) *Tool grants.* Prompts offer **"Allow for this tool"** (`tool` is now a wire `Scope`, up to
three per prompt) only when `policy._scopes_for` includes it: a user-triggered run of a bound
instance (`fs.read`, picker reads and `net.full`; **`fs.write` stays task-only**, D28: a write is
bound to the snapshots of the runs that use it, and a standing write permission to a tool would
outlive the user's attention). The prompt names the tool (`tool_name`, from the index, the
tool's own name, plain, capped, labelled as the tool's, I5). A tool grant is stored with no task,
bound to `(ToolId, hash)`, listed by `ListToolGrants` and revoked by `RevokeToolGrant(grant)`,
**the user's chrome action only** (no model tool calls it; the tripwire covers it): the revoke is
audited (`grant_revoked`, reason `revoked_by_user`) in the transaction that revokes it and takes
effect for the next run (a run in flight keeps what it was mounted with, as for a task grant).
A new version has another hash, so its first run asks again; the chrome shows each tool grant with
the tool, the version it is bound to (or "an older version" when that hash is no longer the
newest), the access, and a Revoke button. At most 100 tool grants are stored (I9: `busy` beyond
it, before anyone is asked). **The user can reach "allow for this tool" without the model:** a
card of a stored tool has, for each capability its manifest declares, one plain button (`Choose a
file for this tool...`, `Choose a folder...`, `Allow the network...`) which sends a `RequestGrant`
for the picker or the network with the instance's origin (a direct click is the user event); the
broker then shows its own prompt with the third button. A model-triggered request never has the
scope, and applying one to a run counts as issuing it for taint purposes (`select_grants`: the
older grant first; the withheld one is simply not mounted. Telling the user which tool grant a run
withheld is not done here: it needs a field on `RunResult` (#167)). **A tool grant serves a
sandbox run of the stored code and nothing else** (round 1): `ReadFile` and `ListDir` keep the
`origin` field, as #87 asked, but the broker **refuses** any origin on them but the default
(`invalid_request`, audited as `bound_read`), because their bytes go back to the agent process and
not to a stored tool's run; and a `RequestGrant` with `user_event` for a `ReadAccess` or
`WriteAccess` (a path the requester chose) is refused unasked (`bound_access`): only the picker
and the network are asked for a tool. Expired tool grants are neither listed nor counted toward
the cap of 100, and the chrome lists every grant the broker holds.

**For S25 and other notes (round 1).** (a) `_origin_of` labels *every* handler run of a stored
instance `user_event`, which holds while the only way a handler runs is a user's event (a patch fires
none, tested at host level in `test_saved_tools_e2e.py`); S25's connection-triggered runs must carry
their own trigger, and `_Live.instances` dies with its task, so a producer that is an instance of an
ended task needs its binding kept differently. (b) The inputs of a bound run are the instance's
state, which the model can set with `patch_state`: the code that runs is the stored hash, and the
taint rules hold, but a user's click then runs it under the tool's grants with inputs the model
chose. That is within the design and is stated here so that nobody assumes otherwise.

(9) *Chrome (I5).* The side panel gets a **Tools** panel (`shell/tools_panel.py`, no GTK in its
model `shell/viewmodel/tools.py`): the saved tools, newest first, each with name, version,
taint badge ("saw your files" / "used the network") and **Open**; a row expands to the version
history (**Open this version**, **Make this the newest**); and the grants list with **Revoke**. It
is a fallback for when the model is not at hand, not app switching: opening shows the tool on the
canvas under the current task, through the same broker request as `open_tool` (so the same taint
rules and the same refusal text); it starts no task, so with none yet it says to talk to the
assistant first. The chrome speaks for itself: a refusal is shown as one of its own sentences chosen
by the broker's reason (the broker's texts are written for the model), and an open that raised the
conversation's task's taint says so. Every name and description is `plain_label` text, capped, spelled
(`visible`) and set apart as "the tool's own name", never in the window title, the strip or the
prompt's own sentences.

(10) *Limits and waits (I9).* The new requests are bounded by schema: draft and package
`MAX_PACKAGE_BYTES`, query `MAX_QUERY_CHARS`, at most 50 results (8 for `FindTools`), 100 versions,
100 tool grants, 32 instances and 20 saves per task. Every broker call from the agent goes through
the link's deadlines; the tests inject the bounds.

**Folded in.** #87 as (1) to (3). #99: the `ToolTaintConflictError` to `denied` mapping test
(through `SaveTool`), the "this imported tool cannot be refined" message (5), and the three wording
fixes (ARCHITECTURE "Taint of an import", `broker/store.py`'s schema comment, `ToolSummary`'s
docstring: a saved version's effective taint includes its lineage). #157's `HIDDEN_TASK` item does
not apply: S24 reads no stored task id (instances, bindings and saves are keyed by live tasks the
broker itself holds), so it stays open for the first step that does. #95 (a newer version from a
bundle) is not done: it needs a screen that shows the user what changes, and the refine and revert
flows here only make versions inside one lineage; the issue gets a comment. #94: a tool that could
be deleted must revoke its tool grants in the same transaction, and `RevokeToolGrant` is the audited
path for it; the issue gets a comment. **Consequences.** A saved tool is as trusted as its hash and
no more: editing the tool is a new version and a new grant. A tool opened into a task taints the
task, so a user who opens an old photo tool that once read their files cannot then give the same
task the network (the refusal says why and what to do). Revert is cheap but adds a version each
time; the 100-version cap is the bound. The `user_event` claim rests on the shell, as every
decision of the chrome does.

**Amendment (#167): the user is told when a tool grant that exists is not applied.** The broker,
and only the broker, decides it, from the `select_grants` result of a run whose binding it verified
(`policy.tool_grant_notices`): a grant for that tool, unexpired, that was skipped gives a notice with
a closed reason, `new_version` (granted for another version, and this one has none of its own),
`not_user_triggered` (the run is bound but a model, patch or connection started it), `taint_conflict`
(withheld by I12) or `protected_place` (the granted place is now on the deny list). The broker sends
`ShowNotice(task, tool, tool_name, reason)` over the owner's connection (the shell serves it, the
broker refuses it, so no agent path makes one); the shell answers `NoticeShown`, shows **our own fixed
sentence** per reason (no path, nothing about what the task read) and the tool's name from the
broker's index, plain, capped and set apart as the tool's words (I5). A run with **no binding**
(`run_code`, D30 (2)(c)) names no tool, so it tells nothing: that is the reading of "model-triggered
run" in #167, since otherwise a notice for a tool with no grant, or one that names no tool, would
fire on every model run. Rate: once per (tool, reason) per task (the task remembers 32, oldest
forgotten), at most 4 notices in flight per connection, each with a 5 s timeout, never awaited on
the run's path (a hanging shell or a failing sink never delays or fails a run), and the shell keeps
the newest 4 without repeats of the same (task, tool, reason) (a notice that is dropped, with no connection or 4 in flight, is
not marked told, so the next run of that task offers it again). `not_user_triggered`, which in shipped code is a connection run that
by D31 (4) never gets a tool grant, is told once per (connection, tool), 64 remembered, not per
task. Lines go when their task ends or the connection drops. `NoticeShown` is an unconditional
acknowledgement: the shell's only drops are an exact repeat (same task, tool and reason) and the
oldest of more than 4 lines, both of display, so there is nothing for the broker to retry. `SkipReason` is unchanged and the audit has no new entry: a notice is
a display of a decision the broker already made, and grants nothing.


## D31 — Tool composition: the broker records every connection and decides it from its own records; values route in the UI runtime, files by a read-only mount, taint before anything flows, one trusted prompt for the one crossing v1 offers (2026-11-15, accepted)

**Context.** S25 wires one stored tool's output port to another's input port. What was there:
`Port`/`PortType` in the package (checked against the spec), `ConnectionId`, `InputMount` and the
`/inputs/<ConnectionId>` mount in the launcher (S14), `RunTrigger.CONNECTION` and the rule that tool
grants apply to `user_event` runs only (D30 (2)), the broker's per-task `instances` (D30 (4)), taint
and context roots (D26, D30 (6)), the prompt machinery (D25) and `net_with_files` (D29 (11)).
What did not exist: any request that names two instances, any record of a connection, the wire
trigger `connection`, and a record of an ended task's instances (`_Live.instances` dies with its
task, D30 note (a)).

**Decision.** (1) *Which instances.* Only instances the broker minted (`open_tool`) can be connected,
at both ends: the broker holds their package by hash and checks the ports against it. An instance
the broker never minted (a `show_ui` tool) is refused with the one text of every unknown instance
(`UNKNOWN_INSTANCE_TEXT`: it says a tool made with `show_ui` must be saved and opened first); the
agent may pre-check an unsaved instance **of the current task** for a better text
("save it first"), never one of another task (that would tell a net task that an fs task's
instance exists). Enforced in the broker (`BrokerService._connect_tools`). Test:
`tests/broker/test_connections.py::TestWhichInstances`.

(2) *The broker's own records.* Producer, consumer, their tasks, taint and ended state come from
the broker's records, never from the request (D30 round 1). The consumer is an instance of the
request's live task. The producer is an instance of **that task** (a same-task connection) or of
an **ended task of the same owner**, kept in `BrokerService._ended` (below); an ended task of
another owner, a live task that is not the consumer's and a task the broker forgot are all **the
same answer as an unknown instance** (#157 is not repeated: a connection would mount someone
else's workspace). *Where the record of ended instances lives.* In memory, per owner, at most 32
ended tasks per owner (the oldest forgotten), written when a task ends (`_apply_ended`), dropped
with the owner's connection. It is **not persisted**: `Owner` is a per-process counter (the
daemon's) and a reconnect gets a new one, so a persisted owner would never match and a persisted
instance could never be checked against an owner. Fail closed, and tested: after a reconnect or a
broker restart an ended task's instances cannot be connected. The accepted residual: whether an
ended task is still in the 32 depends on how many tasks of the owner ended since, fs-tainted ones
included (the same class as D30's "the store is full": one bit about a count, nothing about content).
Test: `TestEndedProducers`.

(3) *`connect_tools(from, to)`.* `from` is (instance, output port), `to` (instance, input port).
The refusals, each one fixed text and pinned word for word, in this order: unknown instance; (the
visibility gate of (8)); unknown port; type mismatch (`PortType` equality, no coercion); a computed
input (defence in depth: a package cannot declare one); an input already connected; the same
instance at both ends; a cycle (a path from the consumer to the producer through the task's
connections); the bounds. The broker mints the `ConnectionId` and keeps the record on
`_Live.connections`. Bounds (I9; `BrokerConfig`, so tests inject them), all **per consumer task**
because a global count would let an fs task's connections show in a net task's answers:
`max_connections_per_task` = 16, `max_connections_per_instance` = 8 (either end), `max_fan_out` = 4
(one output port into this task's inputs), and the value cap `MAX_ROUTED_VALUE_BYTES` = 64 KiB
(the router, (4)). Each is tested at the limit (allowed) and one over (refused).

(4) *Values.* In-memory values are routed by the UI runtime (`agent.routing.ConnectionRouter`, GTK-free,
main thread): a producer's output entry that changes is written to the consumer's input entry
(`Origin.CONNECTION`, validated like any patch, the whole value or none, never past the cap), and
the consumer's `sandbox` handlers that list that input run with the trigger `connection`. Graph
acyclic (3), so a value moves along each edge at most once per change and propagation ends; the
store's own `MAX_DELIVERIES` stays the backstop. The wire carries `RunOrigin(trigger="connection",
binding, connection)`; the broker accepts it only for an instance that is the consumer of the named
connection **of this task** (`_context`), and `policy.select_grants` already applies tool grants to
`user_event` only, so a connection run gets none (tests: `tests/broker/test_connection_runs.py::
TestTheTrigger`; the D30 tripwire is extended in `tests/agent/test_user_trigger_isolation.py`: only
`agent/code.py` builds an origin that says `connection`, and only the canvas's endpoint calls
`UiRuntime.connection_input`). When a user's event and a connection
value are due for the same handler the **newest** event decides the run (it is one run with the
newest inputs, D27 (5)): a connection value replaced by a click is a user's run (the user did click),
a click replaced by a value is a connection run (fewer rights, never more). Tests: `tests/agent/test_handler_runs.py::TestTheTriggerOfARun`,
`tests/agent/test_routing.py` (fan-out, a chain, the cap at and over the limit, a cycle that ends).

(5) *Files.* Within one task, file refs pass as values (one workspace). Across tasks the broker
mounts the producer task's retained workspace **read-only** at `/inputs/<ConnectionId>/` of a run:
opened by the identity the broker recorded (`workspaces.open_workspace`), bound by descriptor
(S14), never writable, never a write into another task's workspace; the code sees a value's file
as an **absolute path under the mount** (the broker, building the payload itself, makes a connected
`file` or `image` input's workspace-relative `path` into `/inputs/<ConnectionId>/<path>`, after
checking it as a `WorkspaceRelPath`; a path that climbs out is refused), so handler code written as
the prompt teaches, `open(inputs["photo"]["path"])`, works unchanged. Only `file` and `image`
connections mount anything: a `text`, `json` or `table` value carries no file, so a consumer fed one
can still use the network. **Which runs get which mounts.** A run gets the `/inputs/<c>` of every
cross-task connection `c` whose consumer is *the instance the run is bound to* and nothing else:
a `run_code` run, a run of another instance and a run of the same instance in a different task
get none; and **a run that holds `net.full` mounts none** (D29 (11) stays: `net_with_files` is
extended from grants to inputs and the run is refused with its own fixed text; `SandboxPolicy`
refuses the same combination below it). Retention is not extended: if the producer's workspace
was deleted or its identity no longer matches, the run is refused with a fixed text and the
connection stays. A producer continued by an heir after the connection was made is a different task
with its own workspace; the mount shows the producer **as it ended**, frozen. Tests:
`tests/broker/test_connection_runs.py` (`TestAConnectionRun`, `TestTheNetwork`,
`TestTheFilesAreGone`: a recording sandbox) and
`tests/broker/test_inputs_linux.py` (`linux`: read, and write, create, delete, rename, chmod, link
all fail). That a `net.full` run mounts nothing is `TestTheNetwork` (host: the run is refused before
a sandbox exists) and `tests/sandbox/test_network.py` (`SandboxPolicy` refuses the combination).

(6) *Taint.* A cross-task connection propagates the producer task's taint to the consumer task
**before anything flows**: set in the same transaction as the audit entry (`connection_made`
with both taints), persisted, like `open_tool`. A connection within one task changes nothing. If the
merge would make the consumer both fs- and net-tainted, the broker asks the user in a **trusted
prompt**, a new subject of the existing prompt machinery (`CrossingSubject`, wire `CrossingAccess`,
scope `once` only: the approval is for this crossing and is never kept). The chrome states in its own plain words
both tools, by their index names set apart as the tools' own, and both effects ("has seen your files"
and "has used the network"); what the model said (a reason) is not part of it, there is none
(I5). The same per-task and per-owner prompt limits as any prompt apply. Approved: the connection is
made, the data crosses, **the consumer's taint is not raised** (the only exception, I12), and the
entry carries the `PromptId` (`Allowed.prompt`, stamped by `ShellPrompts`). Denied, timed out, no
prompt interface or rate limited: no connection, one fixed text, audited. Removing a connection
never lowers a taint (a task's taint is never lowered). Tests: `tests/broker/test_connection_taint.py` (`TestTaintPropagation`, `TestCrossing`: approve,
deny, time out, no prompt interface, rate limited, no prompt when none is needed).

(7) *Lifetimes.* A connection belongs to its **consumer task** (`_Live.connections`) and ends when
that task ends: routing stops (the router asks the broker's list; a connection of an ended task is
not listed), mounts go (a run of an ended task is refused already). **An heir inherits taint, as
D26 and D30 say, and neither connections nor the crossing approval**: an approval is for one
connection of one task, and an heir that wants the data makes a new connection, and is asked
again if it is still a crossing. For each case: end and resume (`start_task(previous=ended)`): the
new task has no connection, the taint of the record, a new prompt if a crossing; `start_task(
previous=live)`: the replaced task ends first, same; a branch from an older ended task: the same
and the producer's registry entry is still there, so the heir can connect afresh; `fresh_context`:
no connection, no inherited taint, so a producer that was fs is a clean task's to connect to (and
taints it); a producer continued by an heir: the mount shows the producer as it ended (5).
Test: `tests/broker/test_connection_lifetimes.py`, one test per case.

(8) *The property (I12), the counterpart of D30 (6).* For a consumer task that is not fs-tainted after the
call, the answer to `connect_tools`, the routed values it receives and the connections listing it can
see are byte-identical to the answers from the same broker state with every fs-tainted task's
instances and every fs-tainted version deleted. In particular a net-tainted consumer that names an
instance of an fs-tainted task is answered exactly like an unknown instance and is never shown a
crossing prompt for it. Enforcement is in the order of the checks in `_connect_tools`:
(a) resolve the consumer (own live task's instance) and the producer (same task, or the ended
registry of the owner); (b) **the gate**: if the producer's task is fs-tainted and the consumer is net-tainted,
the answer is the unknown-instance text, with no prompt, no cap spent and no further read of the
producer; (c) a clean consumer that names an fs-tainted producer takes the fs taint **first**
(persisted, audited as `connection_tainted`) and is then answered by the rules below: it is
fs-tainted after the call, so the property does not apply (the D30 write gate's shape: otherwise
"type mismatch" against "unknown instance" would tell a task that stays clean that the instance
exists); (d) only then ports, types, caps and the crossing. The caps are per consumer task (3), the
connections listing is the task's own, and a net or clean consumer's listing holds no connection to
an fs producer (it would be fs-tainted). **Reachability.** A crossing needs {consumer, producer}
taints to be {fs, net}. (fs producer, net consumer) is the exfiltration direction and is
forbidden by the property: no model request reaches a prompt for it. (net producer, fs consumer)
is the only crossing that prompts. Whether a model can name it: context and taint travel the same
non-fresh chain (D26 (3), D29 (13)), so a task that saw a net task's turns is net itself, and after
`fresh_context` the old instance IDs are gone. An ended task's card is inert and its events are
dropped, so no shell turn carries its ID into a later task: the model learns an ID from the user in
chat or from the tool store (a saved tool's description can hold one, and `find_tools` shows it to a task that may see
that tool), which is why the instances of another task are read-only to the model (below): an ID
that leaks that way can name a producer but not change what it passes on. The refusal is one fixed
text whatever the instance holds, so `patch_state` on it is no oracle for a guessed value.
The acceptance "a taint-crossing connection prompts" is met at the broker, through IPC
(`test_connection_taint.py`, `test_connection_prompts.py`). The prompt is therefore reachable,
narrowly, and **a net-tainted consumer after
an approved crossing does not exist** (the approved case is an fs consumer, which stays fs). v1
offers no way, for the model or the user, to connect fs data into a net task: no chrome "connect"
action and no listing of instances (a listing would be a new leak surface); the user-initiated reverse
crossing is left to the S25 polish issue. `tests/broker/
test_connection_noninterference.py` runs one script against a state and the same state without its fs
tasks' instances, from a net consumer and from a clean consumer that stays clean, and demands equal
answers, equal listings and equal routed values (`agent.routing` is driven from the broker's
listing, with a secret in the fs producer's output).

**What a task is told about the canvas (rounds 2 and 3).** Every answer that takes an instance ID or
reports the canvas, and the one text each gives: `patch_state` (`FROZEN_TEXT`) and `save_tool`
(`CANNOT_SAVE_TEXT`) answer one text for every tool that is not a current-task tool on the canvas (never
shown, closed, inert, another task's), and read no state first; `connect_tools` answers one text
(`CROSS_TASK`) for a producer of an earlier task, whatever the canvas shows, and names the canvas only
for a tool of its own task (`NOT_ON_CANVAS`); `show_ui` and `open_tool` report how many tools **of this
task** are on the canvas (an earlier task's cards are not counted: #171), and `placement` closes
only what the canvas holds, which no answer reports. No other model tool takes an instance or reads
the canvas. **Residual, exactly.** The task that closes cards needs no instance ID (`replace` closes all of them,
`stack` the oldest); a later task that holds the IDs (from the tool store or the user) can learn
which of up to 4 cards were closed, because a connection routes values only while both of its cards
are shown: a producer whose card was closed before the connect never gives the consumer's input
a value, so the input never receives one. That is seen only in the consumer's own state,
in one direction (closing is the only act, and nothing flows back to the closer), at most one bit per
connection and at most log2(5) bits per closing task.
A crossing denied by the broker's *timeout* carries no PromptId (the interface that mints the id
does not return it when the broker's own timer ends the wait); a denial the user answered does.

**What a connection passes on is its producer's own (round 1).** The router passes on the producer's
store, so no task but the producer's may write it: `patch_state` and `CanvasTools.patch` refuse an
instance that is not the current task's (an ended task's, whose card is inert, or another's) with one
fixed text, and an ended task's sandbox results are dropped (its runs are stopped). The user's own
edits of an old card still work, they are the user's. This amends D26 (5) (an ended task's instances no longer take `patch_state`), D24 and D30 (2): `patch_state` of a
tool that is connected as a producer is passed on, and the consumer's `sandbox` handlers that read it
run (trigger `connection`, no tool grant), so "a patch never starts a run" and "a stored handler
runs only on a direct user input" hold for the tool patched, not for the one fed. The ended-instance
record keeps fs tasks in a ring of their own (32 per owner), so their ending cannot push a clean or
net task's instances out of it. A clean consumer that named an fs instance takes the taint first and
every refusal after that says so. `connect_tools` answers "connected, but nothing flows yet" when
either tool is not on the canvas, because values flow only while both are shown (open them with
`stack`).

(9) *Chrome.* The Tools panel gets a Connections list for the current task (`ListConnections`):
producer tool and port, consumer tool and port, the effect on the task ("passes on: saw your files",
"passes on: used the network", none), "you approved this" for a crossing, and **Remove**
(`RemoveConnection`, the user's chrome action only; no model tool). Names are the tools' own, plain,
capped. The canvas shows instances **side by side** (a flow of cards that wraps) instead of one column.

(10) *Model texts.* `connect_tools(from_instance, from_port, to_instance, to_port)` joins the model
tools, and the system prompt becomes v8: connect only saved tools, one value type per port, an
instance of an ended task is connectable in the same conversation only, a crossing asks the user. A
connected value reaches the model only as framed data (`agent.untrusted`, as a canvas event does).
The fixed texts are pinned word for word in `tests/broker/test_connections.py::TestTexts` and
`tests/agent/test_composition_e2e.py` (the model's `connect_tools`, with the fake provider).

**Known limits.** (a) A cross-task `image` value reaches the consumer's code (under `/inputs`, with
`root`), but the consumer's own image widget resolves refs in the consumer's workspace, so it shows
not-found; showing a producer's file in the consumer's widget would need a read-only resolver over
the mount and is not done.

**Folded in.** #25 is closed by this PR. #157's owner check is done for the connection path as (2);
`start_task(previous=)` still accepts another owner's ended task (a comment on #157). #168 items:
see the PR. **Consequences.** A connection is a few records in memory and one transaction at
the moment it is made; nothing about it is persisted, so a broker restart ends them with their tasks
(tasks do not survive a restart anyway). After a reconnect the model has to open its tools again
in the new task, and an old task's tools cannot feed it. A net.full run of a consumer with a
cross-task input is refused while the connection stands; removing the connection is the way out.

## D32 — Nix flake and packaging: nixos-unstable pinned by the lock, Python 3.12, nixpkgs packages with the lock's wheels only where nixpkgs cannot match it, a store-path runtime manifest the broker builds its `RuntimeSpec` from, an allowlisted source (2026-11-15, accepted)

**Context.** S26 gives the project reproducible builds and a dev shell, and is the last step before
the NixOS module (S27) that needs the package, the sandbox runtime closure and a dev environment.
What exists: a `RuntimeSpec` that accepts `/nix/store` paths (D13, D27) and a broker that builds the
system one (`RuntimeSpec.merged_usr`), a Linux image and CI job that define today's system
dependencies (the Dockerfile) and how the suite runs headless (`scripts/linux-session`), and
`uv.lock`, which pins every Python dependency for macOS and Linux. The host that develops this
(server03) has no Nix and no root, so the flake is built and checked in the `nixos/nix` container.

**Decision.** (1) *nixpkgs.* `nixos-unstable`, pinned by `flake.lock` (the revision is in the file; an
update is a reviewed commit). Not the newest stable, `nixos-26.05`: it has `anthropic` 0.97,
`httpx2` and `httpcore2` 2.3, `numpy` 2.4 and `regex` 2026.4, all below the floors in
`pyproject.toml` (`>=1.13`, `>=2.13`, `>=2.13`, `>=2.5.4`, `>=2026.9.29`), and `nix` refuses a package
whose runtime dependencies do not satisfy them (`pythonRuntimeDepsCheck`). Unstable has all of them
but `onnxruntime` (1.27, the floor is 1.31). Move to stable when 26.11 has them. **Python 3.12**,
`pkgs.python312`: `.python-version` pins it, the image and the macOS job's floor run it, and 3.14
(nixpkgs' default there) fails the `gtk` smoke test (#47).

(2) *Packages from the lock.* A package nixpkgs lacks, or has at a different version than the code was
written and tested against, is the wheel that `uv.lock` names: `nix/locked-wheel.nix` reads the URL and
the SHA-256 from the lock itself, so there is no second list of versions or hashes. These are
`onnxruntime` 1.31.0 (nixpkgs 1.27; a manylinux wheel, patched with `autoPatchelfHook`),
`anthropic` 1.13.0 (nixpkgs has 2.3, another major, and its `google-auth` dependency pulls in a
`grpcio` that builds from source), `import-linter` 2.15 and `grimp` 3.17 (not in nixpkgs; the dev shell
runs `lint-imports` and `tests/test_import_contracts.py`). That is **not uv2nix**: it would
bring three more flake inputs (`pyproject-nix`, `uv2nix`, `pyproject-build-systems`) to resolve the
fifty-three packages of the lock, of which nixpkgs has all but four at a version that satisfies
`pyproject.toml`; four wheels are less to review than a second package manager. If a fifth package
needs this, it is one more `lockedWheel` entry; if the list grows past a handful, uv2nix is the answer.
**Version differences from `uv.lock` that matter**, in the dev shell and the package (nixpkgs, then
the lock): `pydantic` 2.13.4 (2.14.0), `mypy` 2.3.1 (2.4.0), `ruff` 0.17.4 (0.16.10),
`pygobject-stubs` 2.16.0 (2.17.0), `types-regex` 2026.11.7 (2026.9.29), `hypothesis` 6.168.1
(6.168.5), `coverage` 7.17.0 (7.16.2), `pluggy` 1.7.0 (1.6.0). The same: `pytest` 9.1.1, `pytest-cov`,
`numpy` 2.5.4, `regex` 2026.9.29, `PyGObject` 3.58.0, `jiter` 0.17.0, `httpx2` and `httpcore2` 2.13.1.
GTK is 4.24, libadwaita 1.10 and VTE 0.84, where the image has Ubuntu 24.04's. The Linux container job
stays the check against the lock's exact versions: ruff format and lint and mypy run only there, the
Nix job runs the suite and `lint-imports`, so that a difference that matters shows up as a failing
test.

(3) *The package.* `tumbleweed` is a `buildPythonPackage` (so that the dev shell's Python can hold it,
(5)) over the nixpkgs Python set with the overrides above, built with `uv_build` from nixpkgs (the build backend named in `pyproject.toml`;
nixpkgs' is 0.13 and the project asks for `<0.13`, so the build runs with `--skip-dependency-check`:
the backend only reads `pyproject.toml` and packs `src/`), `wrapGAppsHook4` for the typelibs, schemas, GStreamer plugin path and gdk-pixbuf
loaders (applied once, through the Python wrapper). The programs the code runs go on **the broker's
wrapper alone** (`tumbleweed-broker`, wrapped again after the Python wrapper): bubblewrap,
slirp4netns, `prlimit` (util-linux) and `btrfs` (the snapshot backend, D28) on its `PATH`,
`libseccomp` on its `LD_LIBRARY_PATH` (`tumbleweed.sandbox.seccomp` loads `libseccomp.so.2` by name,
and a store path has no system search path) and the runtime manifest (4). The shell passes its
`PATH` on to the user's terminals, and on NixOS the store's non-setuid `mount` and `umount` would
shadow `/run/wrappers/bin` there, so it gets none of this. Every program drops `PYTHONPATH`,
`PYTHONHOME` and `PYTHONSTARTUP` from its environment and sets `PYTHONSAFEPATH=1`: nixpkgs' Python
finds the package's dependencies through its own `sitecustomize`, which a `sitecustomize.py` on a
caller's `PYTHONPATH` would replace and then run as the program, and the same sitecustomize runs the
import lines of a `.pth` file in a `NIX_PYTHONPATH` (and takes `NIX_PYTHONPREFIX` and
`NIX_PYTHONEXECUTABLE`), so those three are dropped too (the wrapper sets none of them: each
program's script adds its own paths). The install check proves that neither a `sitecustomize.py` on
`PYTHONPATH` nor a `.pth` in `NIX_PYTHONPATH` runs, in every program. Unsetting names one variable at a
time (`PYTHONPYCACHEPREFIX` would make a program run a `.pyc` of the caller's), so each program's
script also runs in isolated mode: the postFixup hook appends ` -I` to the shebang of every
`.*-wrapped` script, which makes the interpreter ignore every `PYTHON*` variable and the user site (the
`NIX_PYTHON*` unsets stay: nixpkgs' sitecustomize reads those from `os.environ`; the scripts add their
own paths, so `-I` takes none away), and the install check plants a `.pyc` under `PYTHONPYCACHEPREFIX`
over a module every program imports and shows it does not run. What a wrapper cannot close are the
native routes into a process: `LD_PRELOAD`, `GIO_EXTRA_MODULES`, `GST_PLUGIN_PATH`, `GTK_MODULES` and the
like are the loader's and the libraries', not the interpreter's; they are the caller's own environment
and outside what this package defends.
**Known limit, for S27 (#174):** the shell's wrapper still puts on its `PATH` the Python of the package and
the `bin` of its dependencies (python3, pydoc, f2py and the like, the `bin` of idna, httpx2, cffi,
httpx, charset-normalizer, numpy and onnxruntime, gobject-introspection's and glib's tools and gettext),
and on its `XDG_DATA_DIRS` the schemas of gsettings-desktop-schemas, gtk4 and pipewire; the terminal
builder copies `PATH` and `XDG_DATA_DIRS` from the shell's environment (`INHERITED_VARIABLES`), so a
terminal of the installed shell sees them (`PYTHONPATH` and `PYTHONSAFEPATH` it does not: they are not
listed). Giving terminals the pre-wrapper environment means the outer wrapper keeping it in a variable
that `child_environment` restores, with its tests (I5), which is not a small change to take here.
The shell and the render preview show images through one gdk-pixbuf loader cache over gdk-pixbuf,
librsvg and the WebP loader (`nix/pixbuf-loaders.nix`; the hook's own holds no WebP, and D21's
`PixbufDecoder` refuses every WebP without it); the test that shows a WebP fails, not skips, under
`TUMBLEWEED_REQUIRE_NIX_RUNTIME`. The microphone's plugins (`gst-plugins-good` for `pulsesrc` and
`autoaudiosrc`, `pipewire` for `pipewiresrc`, the three `voice/gstreamer.py` tries) are in the package
and the dev shell. The wrapper also sets `TUMBLEWEED_BROKER_SPAWN=0` by default: the shell would
start a broker as `sys.executable -I -m tumbleweed.broker.daemon`, and an installed program's
interpreter has none of the packages (each wrapped program adds them to its own `sys.path`), so the
broker is `tumbleweed-broker`, started by the user or, from S27, by its systemd user service. `systemd-run` (the limits scope) is the host's. whisper.cpp and
Piper are not in the package: they are services the user points the config at (D20, D23); the dev
shell has them. An install check starts every `[project.scripts]` entry with `--version`.

(4) *The sandbox runtime.* `nix/runtime.nix` builds `python312.withPackages [numpy pillow]` and a
manifest, `tumbleweed.nix-runtime/1`: the closure's store paths (from `closureInfo`, so each one is
named; there is no `/nix/store` as a whole), the interpreter and the `PATH` inside the sandbox, as
JSON. The wrapper sets `TUMBLEWEED_RUNTIME_MANIFEST` to the manifest's store path, fixed at build
time. `tumbleweed.broker.nixruntime` reads it when the daemon starts and builds the `RuntimeSpec`
(mounts, interpreter) and `BrokerConfig.sandbox_path` from it. It accepts only: a file inside
`/nix/store` (the name and where it resolves to), at most 256 KiB, a strict model, mounts that are each
exactly `/nix/store/<32 characters>-<name>` and, by `lstat`, a directory or a regular file (never a
link, so none leads out of the store), no duplicates, and an interpreter and `PATH` entries
inside a mount. **The trust anchor is the wrapper's `--set`**, made at build time: a location in the
store proves that a file is immutable, not who made it (any Nix user can add store paths), so these
checks keep a mistake or a stray variable out and do not authenticate a manifest. What the broker's
environment names is what the broker runs. Anything else stops the broker from starting; there is never a fall back to `/usr`
(a Nix system has none, and a broker over a runtime it was not given must not run sandboxes). With
the variable unset the broker uses the system runtime, as in the image, so nothing there changes.
`RuntimeSpec` still refuses a mount under a home directory, and a store path is immutable once made,
so no sandbox and no user can change a mounted closure. The Dockerfile's runtime and the Nix one agree on what D27 needs: a Python with
Pillow and numpy found as `python3` on the sandbox's own `PATH`, no `/usr/lib/python3`, no
alternatives links (Nix has none). One difference is deliberate: the runtime's `python3` is a small
wrapper that sets `OPENBLAS_NUM_THREADS=1` and `OMP_NUM_THREADS=1`, because numpy's OpenBLAS starts one
thread per CPU with a large buffer each, which the sandbox's memory limit refuses (the first run of the
real-closure test failed with "OpenBLAS error: Memory allocation still failed"; Debian's reference
BLAS has no threads). `tests/sandbox/test_nix_runtime.py` runs a real sandbox over the
real closure: it imports both, sees `/nix/store` holding exactly the manifest's paths, and sees no
home and no `/usr`.

(5) *The dev shell* has Python 3.12 with the project's dependencies and dev tools (`pytest`, `mypy`,
`hypothesis`, `import-linter`, `pygobject-stubs`, ...), `uv` and `ruff`, GTK 4, libadwaita, VTE,
gdk-pixbuf with the one loader cache that holds WebP (D21; `GDK_PIXBUF_MODULE_FILE` is set to it, as in
the package), GStreamer with its base and good plugins and pipewire's, bubblewrap, slirp4netns,
libseccomp, `prlimit`, `btrfs`, whisper.cpp, Piper, weston (`scripts/linux-session` starts it) and
`dbus-daemon`. The Python holds the installed `tumbleweed` (what `python -I` and the tests' minimal-environment
subprocesses import, which `PYTHONPATH` cannot give them) and `PYTHONPATH` is `src/`, so the process
under edit imports the tree; the subprocesses see the source as of when the shell was entered. The
manifest of the real closure is in `TUMBLEWEED_TEST_RUNTIME_MANIFEST` for the test above. The dev
shell sets no `TUMBLEWEED_RUNTIME_MANIFEST`: a broker the shell starts on demand (the installed copy as
of entering the shell) therefore uses `/usr`, which a NixOS host lacks, and its sandbox runs fail;
work on sandbox runs from the dev shell starts the packaged broker and the shell with
`TUMBLEWEED_BROKER_SPAWN=0` (README).

(6) *Secrets.* The Nix store is world-readable, and a flake's source is copied into it, so the
package's source is an allowlist (`lib.fileset`: `pyproject.toml`, `README.md` and `src/`, without
any file whose **name** the `.gitignore` secret patterns or byte-code match: a key under another name
is not found) and the flake's own source is checked. `.gitignore` is the one list: `nix/gitignore.nix`
reads it, `nix/secret-names.nix` turns its secret globs into the source filter, and
`nix/secret-scan.nix` scans for the same patterns (a check asserts that the filter drops each kind of
name and keeps ordinary ones). `nix flake check` has three checks: the flake's source (what `nix` copied: with a git checkout
the tracked files, with `path:` the whole directory) holds nothing the "Secrets" section of `.gitignore`
names; the package's source holds nothing the whole `.gitignore` names and has exactly the three
top-level entries; and the scan itself fails on a fixture with `.env.local` and `SERVER.PEM` (no test plants a file named
as the real key) (a
scan that matched nothing would pass forever). The patterns are read from `.gitignore`, so a pattern
added there is scanned for with no second list. What no check can undo: with `nix build path:.` an
ignored key in the directory is already in the store when the check runs (as with `builtins.getFlake` on
a path, or any `path:` source), which is why the README says never to keep one there; the flake is used
from a git checkout, and the macOS recipe builds from `git archive HEAD`, which holds the tracked files
only.

(7) *CI.* A job `nix` (Linux x86_64, parallel to `linux` and `macos`, its own `timeout-minutes: 60`,
`contents: read` like the rest): the install action `cachix/install-nix-action` pinned by commit SHA
(v31.11.3), no binary cache but `cache.nixos.org` (public, no secret). The action writes `access-tokens =
github.com=<the job's token>` into `/etc/nix/nix.conf` whatever its inputs say, and the suite, which is
this PR's code, can read that file; nothing here needs the token (the inputs are fetched from public
archives), so the next step deletes the line, restarts `nix-daemon` and fails the job if
`nix config show access-tokens` is not empty or the token is in a Nix configuration file. Then `nix flake check`
(builds the package, the runtime and the checks on x86_64), the aarch64 outputs evaluated
(`nix flake check --all-systems --no-build`, and the derivation paths of the aarch64 package, runtime
and dev shell), every program of the built package started with `--version`, the installed broker started under
temporary XDG directories and answering `tumbleweed-tools list` over its socket (the wrapper's `PATH`,
`LD_LIBRARY_PATH` and manifest, with `--allow-unenforced-limits`: a runner has no systemd user scope;
a sandbox run *through* the installed broker is not in this job because no command-line program
drives a run (`tumbleweed-tools` lists, shows, exports and imports; runs come from the agent), and
`--allow-unenforced-limits` already covers the missing systemd scope; it is S27's VM test (#174); the sandbox over the same closure is
`tests/sandbox/test_nix_runtime.py`, which also runs the handler
shim under the closure's interpreter), and `lint-imports` and
the whole suite inside `nix develop` under `scripts/linux-session`, with `TUMBLEWEED_CI=1` (the
guard) and `TUMBLEWEED_REQUIRE_NIX_RUNTIME=1` (the real-closure test cannot skip). The runner is not
the image, so the job prepares it: unprivileged user namespaces on (as the Linux job does),
`python3-pil` and `python3-numpy` and `dbus-daemon` from apt (the tests that use the system runtime,
`merged_usr`, need what the image has), the `tumbleweed-peer` user and sudo rule of the Dockerfile (the
real-uid IPC tests), and unused SDKs removed first, because the dev shell's store is about 13 GB, most
of it Piper's PyTorch, and `/` of a runner is small. **Cost.** #161: the Linux job's slices (D36) take
about 13 to 15 minutes each (D36). This job is the same suite plus a download of the
dev shell on every run (the store is not cached between runs: an action cache would be one more
thing trusted with the store's integrity), so plan on about the same, 25 to 35 minutes, in parallel
with them; compiling nothing. It is still one job, with its own 60-minute limit.
Format, lint and mypy are not repeated: they would test nixpkgs' ruff and mypy, not the locked ones.

(8) *The suite on a Nix host.* The first full run in the dev shell failed 83 tests, for four reasons, none
of them in the code under test: the project was not importable under `python -I` (above); processes the
tests start with a minimal environment lost where GTK's typelibs and modules are, so
`tests.plugins.host.LIBRARY_LOCATION_VARIABLES` names the variables that say so (all unset on the
image) and the three tests that build such an environment pass them on; `bwrap` is not in `/usr/bin`,
so the helper that runs it with an empty environment resolves it first, and the test that wraps it
does too; and Nix's Python wrapper sets `PYTHONNOUSERSITE` in the interpreter it starts, which two tests
that list a child's environment now allow by name. Two tests that list a package's modules needed
the new ones (`broker.nixruntime`, `core.version`). The Linux job's results are unchanged.

The first CI run, on a GitHub runner, failed 5 tests and errored 1, which the Ubuntu container used
locally had not shown: the runner keeps `/lib32` and `/libx32` links in `/` (the system runtime
mirrors them; one test used `/lib32` as the mount that does not exist, another listed the root), a Nix
shell's `TMPDIR` is a long directory that is not under `/tmp` (two session-bus tests built a D-Bus
socket path over the 107-byte limit, and a test of grants inside `/tmp` used pytest's directory), and
the second error was the first one's daemons left running. The tests now name a path no host has,
accept the optional links, make the bus's socket directory short and a grant's directory under `/tmp`
itself, and clean up a bus that did not start. Local runs of the suite use the same layout (the links, a
long `TMPDIR`).

(9) *Entry points.* Every `[project.scripts]` program answers `--version` (`name version`, from the
package metadata, `tumbleweed.core.version`), before any display, broker or key: the shell had it,
the render preview, the broker and `tumbleweed-tools` get it, and `tumbleweed-sandbox-exec` answers
it as its own single-file source does (stdlib only, imported lazily so that sandbox runs, which start
it with `-S`, do not pay for the metadata machinery). `tests/test_entrypoints.py` starts each one
listed in `pyproject.toml`, so a new script without `--version` fails there.

(10) *Local builds* use the `nixos/nix:2.35.6` image, pinned by digest (the README gives it), with one
named volume for the store; the tests do not use it. **Nix itself is not pinned by the flake**:
locally it is the image's (by digest), in CI the version the pinned install action installs, so a
different Nix can evaluate the same lock; nothing here depends on a version-specific behaviour beyond
flakes and `nix config show`.

**Consequences.** `flake.lock` joins `uv.lock` as a file to review on update, and the two are
independent: a lock change that moves a locked wheel moves the Nix build with it, since `locked-wheel.nix`
reads the lock. A dependency added to `pyproject.toml` must exist in nixpkgs at a version that satisfies
it, or be a `lockedWheel`; the build fails otherwise (`pythonRuntimeDepsCheck`), which is the point.
macOS has no outputs: no Nix build of a Linux sandbox runs there (README: the container).

## D33 — NixOS kiosk VM: the broker as the user's systemd service, a btrfs home the user owns, an autologin kiosk with escape hatches, and a VM test that proves the mechanism with a test-only peer (2026-12-02, accepted)

**Context.** S27 is the last step of v1: the target OS (ARCHITECTURE section 11) that boots into the
shell. Everything it needs exists: the package and the sandbox runtime closure (D32), the btrfs
snapshot backend (D28), the trusted prompt (S18) and the limits scope that D28 and #73 left to "the
real target". What was never run for real is the whole: a broker under a user manager with a systemd
scope, Landlock and seccomp on a kernel that has them, and a btrfs home the user owns. This step runs
it, and its acceptance is a test.

**Decision.** (1) *The module.* `nixosModules.default` (`nix/module.nix`) defines `services.tumbleweed`:
`enable`, `user` (the one user the kiosk is for), `package` (the flake's own, with the runtime
manifest in its wrapper), `settings` (a TOML attribute set), `btrfs` (the layout of (4)), `piper` and `kiosk`
(the session of (5)). Nothing in it is a setting that weakens a sandbox: there is no option, flag,
unit, provider or environment variable that makes the broker grant without the user's prompt, run
without Landlock, or run without enforced limits (a reviewer can grep the module, the package and the
image for `allow-unenforced-limits`, `no-landlock` and for a way to grant; the VM test asserts that the
running broker has none of them, (7)).

(2) *The broker is a systemd user service,* `tumbleweed-broker.service`, `wantedBy default.target`, for
the configured user only (`ConditionUser`). It starts with the user's manager, so it exists before the
shell does and outlives a shell that crashes. The shell does not start one (#156): the package's wrapper
sets `TUMBLEWEED_BROKER_SPAWN=0` with `--set-default`; the kiosk session never overrides it, and the
VM test shows one broker process whose parent is the user manager and the shell's environment holding
`0`. Its hardening is what a process that makes namespaces for a living can take: `NoNewPrivileges`
(bubblewrap is not setuid here; the seccomp filter needs it anyway), `UMask=0077`, `LockPersonality`,
`RestrictSUIDSGID`, `RestrictRealtime`. **Not set, and why:** `ProtectSystem`, `ProtectHome`,
`PrivateTmp`, `PrivateDevices`, `Protect*`, `RestrictNamespaces`, `CapabilityBoundingSet`,
`SystemCallFilter` and `MemoryDenyWriteExecute`. A user manager can apply the first group only inside
a user and mount namespace of its own, which the broker would then be in when it makes the sandbox's
(nested namespaces and the mounts of `/nix/store` paths are what bubblewrap does, and the broker
needs the user's real home to decide grants); `RestrictNamespaces` and a syscall filter would stop
bubblewrap, slirp4netns and `systemd-run`; MDWE breaks libffi closures (ctypes loads libseccomp).
The kernel and the launcher enforce the sandbox (Landlock, seccomp, namespaces, the scope's cgroup);
the unit adds no second, weaker copy of them that could fail differently. `systemd-run` is on the
unit's `PATH` (the package's wrapper has the rest). The unit passes no secret: the key is read by the
shell from the user's `0600` file (I6), the unit has no `Environment` that holds one, and the broker
never sees it. `PYTHONUNBUFFERED`/`PYTHONUTF8` are not set (they are ignored under `-I`, #175): the
broker logs through `logging` to stderr, which is line-buffered, and the journal is UTF-8.

(3) *Config.* `settings` is rendered to TOML and **copied** to `~/.config/tumbleweed/config.toml` if it
is not there (never over the user's own edits): the config reader refuses a symlink and a file that
is not the user's (D-config), so a store path cannot be the file. It holds the STT and TTS endpoints
(`[voice] stt_url`, `[voice.tts]`), the model and the base URL, and **no secret**: a key in the file is
refused by the reader, and the module offers no option that would put one in the store. The API key
goes in `~/.config/tumbleweed/api-key` (mode 0600), which the user creates at first use. The Nix
store, the image, the units and the environment of the shell and the broker never hold it.

(4) *The home is btrfs and the user owns it.* The file system that holds `/home` is btrfs (the
module asserts it, and that the home is inside it), mounted with `user_subvol_rm_allowed` (the
module adds it to that mount's options), which lets an unprivileged user delete a subvolume of
theirs; the option applies to the whole file system. **D28's premise was incomplete:** a *read-only*
subvolume (every snapshot) is `EROFS` for its owner whatever the mount option (found in review),
so retention, discards and `delete_all` would all have failed and whole-home snapshots would have
filled the disk. `BtrfsCli.delete` therefore clears `ro` first (`btrfs property set -ts ... ro
false`, which the owner may do) and then deletes; the VM test has the broker delete an orphan
snapshot at its start. `tumbleweed-home.service` (a root oneshot before `systemd-user-sessions`)
makes `/home/<user>` a **subvolume owned by the user** (converting a plain directory, as an image
has it, by `cp -a --reflink` into a new subvolume, once), `.snapshots` in it for snapper (root's,
as snapper requires), and, as the user, `~/.local/share/tumbleweed/btrfs-snapshots`, a subvolume
with mode 0700 that the broker is started with (`--btrfs-snapshots`, new in this step:
`SnapshotSettings.btrfs_directory`, which no command line could set before, so the backend had
never run in a daemon). **The root service never trusts the home.** It runs on a tree the user
owns, so everything under the home is done *as the user* (`runuser`): a link the user plants
(`~/.config` -> `/etc`) is then only as powerful as the user (the review's probe turned `/etc`
into the user's with the first version, which chowned and chmodded through links; the VM test
plants such links and checks that a root directory stays root's). What root does itself is the
home subvolume (a sibling in `/home`, a directory root owns) and `.snapshots`, created only if
nothing is there and never chmodded (snapper refuses one that is not a root-owned subvolume).
**The conversion is recoverable:** it copies into `<home>.new`, renames the home to `<home>.old`,
then `.new` into place, then removes `.old`; at its start, a missing home with a `.new` and an
`.old` finishes the swap (the copy is whole whenever the home is missing) and one with only an
`.old` puts it back, so a power loss never leaves the next boot to make an empty home and delete
the old one (the VM test runs both cases, and a fresh one). The image's home is converted at its
first boot, and the VM test mounts its `/home` before the activation that makes homes
(`neededForBoot`), so that path runs there too. Layout: the user's home is one subvolume, so a
broker snapshot is of the whole home (D28's accepted risk), and the snapshot subvolume is
**inside** it: a snapshot leaves a nested subvolume out, so it does not snapshot itself, and
`~/.local/share/tumbleweed/` is on the deny list as before. A snapper timeline config for
`/home/<user>` (hourly, kept by snapper's own limits) is the user's whole-home history, apart
from the broker's per-run snapshots. `BtrfsCli` is given the `btrfs` program as an absolute path: on Nix the
package's wrapper sets `TUMBLEWEED_BTRFS_PROGRAM` to btrfs-progs' store path (`--set`, like the
runtime manifest; "owned by root" proves nothing in the store, where any user can add root-owned
paths), and no lookup is made. **Without that anchor** (Debian and the like) it looks the program
up in the system's directories and then the *absolute* entries of the broker's `PATH`, never a
relative one, and uses it only if its resolved path and **every directory above it** are root's and
writable by nobody else (**defence in depth**; on Nix the lookup always refuses: `/nix/store` is
group-writable, and on a single-user install it is the user's, where the broker would use copies).
The reason for the absolute path: the tool used to run with a fixed `PATH` of `/usr/...`, which a
Nix system has none of, so the backend silently fell back to copies there; the VM test now checks
the backend that took the snapshot, not only that the files came back.

(5) *Login: the password is chosen at the first boot (the user's decision).* **No password is in
the image, the store, a unit or an argument list**, and nothing of PAM is changed: stock stacks
everywhere. The user is created locked. `tumbleweed-first-boot.service` runs before greetd
(`requiredBy`: without a password set the kiosk does not start) on the console (VT1): it asks
twice for a password of at least 8 characters (blanks kept; Ctrl-C, Ctrl-Z, Ctrl-\\ and Ctrl-D only ask again,
and a failure restarts the unit), writes it with `chpasswd` through a pipe (read
into the shell's memory from the terminal, never an argument) and only then writes the marker
`/var/lib/tumbleweed/first-boot-done`. The unit has `TimeoutStartSec=infinity`: a documented exception to "every wait has a timeout"
(CLAUDE.md), because the wait is for a person typing, and a timeout would end the prompt and leave
the kiosk unstarted. **If the prompt is interrupted** (power loss, a crash with
a half-typed password) nothing was written, the marker is absent and the next boot asks again; if
the power fails after `chpasswd` and before the marker, it asks again and the new answer
replaces the old, which is harmless. Later boots skip the unit (`ConditionPathExists`) and greetd
logs the user straight into the kiosk, which needs no password; the greeter (after a session
ends) and the second console (`getty@tty2`) use the chosen one. (An earlier design with a
documented default password, expired at the first boot, had to override the PAM account phase of
`greetd` and of `systemd-user`, because an expired password aborts the autologin and the user's
manager; it also left the greeter accepting the default unforced. This design has neither.) The
console is unauthenticated after the first boot by design (autologin); the user has no sudo, root
is locked, and no network service listens, so a password protects the second console and the
greeter only.

Session: greetd with an **initial session** that logs the user into the kiosk (Cage, `-s` so that
VT switching works, running `tumbleweed-kiosk-session`: it starts the broker service if it is not
up, runs `tumbleweed-shell`, and `exec`s `foot` if the shell exits non-zero, so a crash leaves a
terminal and the user's own shell; a zero exit ends the session). When a session ends greetd shows
a text greeter (tuigreet) that offers the Tumbleweed kiosk and the fallback **Sway** session (both
`wayland-sessions` entries; `programs.sway`). While the kiosk runs, `Ctrl+Alt+F2` is the second
console and `Ctrl+Alt+F1` is the kiosk again (the VM test does both from inside Cage: the escape
hatch for a hung shell). PipeWire (with PulseAudio and ALSA compatibility, rtkit) for the
microphone and speech. **No sshd**; the firewall stays at NixOS's default; the VM test finds no
listener but the DHCP client (the image's network configuration differs from the test's, and has no
service either: nothing in the module listens).

(6) *Images.* `packages.<system>.kiosk-image` (`nix/image.nix`) for `x86_64-linux` and
`aarch64-linux`: a raw GPT disk made by `image.repart` (an appliance image, not rebuilt in place):
an EFI system partition with systemd-boot and a UKI, and a btrfs root of 20 GiB (sparse; zstd,
`noatime`, `user_subvol_rm_allowed`) holding the store and the home. **The disk grows by
resizing the image file and rebooting** (`boot.growPartition`, `autoResize`): there is **no
administrator account in the image by design** (no wheel, no sudo, root locked); adding one would
make root available to anyone at the second console. An eval check asserts the image's root has
the mount option, the growth and no admin (the VM test's node replaces `fileSystems`, so it cannot
see the image's). x86_64 is built by CI on every PR (`kiosk-build`, which does not boot it) and
booted by hand under KVM (autologin to the shell, a screenshot); **aarch64 is evaluated, not
built**, and Parallels is untested: #177. The image's first-boot password prompt is the module's
(the VM test drives it); the image boots to it on VT1.

(7) *The VM test* (exposed as `packages.x86_64-linux.kiosk-vm-test`; `nix build .#kiosk-vm-test`
on a host with KVM and the `nixos-test` feature; not in `checks`, which `nix flake check`
builds). It boots the module in a VM three times (first boot with the prompt, a power loss in it,
a second boot) and proves, in the PLAN's order: the kiosk session starts the shell; a shell crash
(`SIGKILL`) yields `foot`; the fallback Sway session and the kiosk are offered (the `.desktop`
files greetd's greeter reads), the greeter takes the chosen password (blanks kept) and starts the kiosk
by default (Enter), and Sway through the greeter's session choice; VT2 takes the chosen password
and refuses another; a SIGTERM to Cage (what `pkill cage` from VT2 sends; Cage's process is `.cage-wrapped`) ends the session and the
greeter comes back (see (12)); the broker service runs as the user, as the only broker, started by the
user manager, the shell holding `TUMBLEWEED_BROKER_SPAWN=0`; a sandboxed run succeeds through the
installed broker; a write run followed by an undo restores the files; home is btrfs, a subvolume,
with snapper's timeline on and a snapshot made. **The mechanism, not just the outcome:** the undo
used the btrfs backend (the audit entry says `["btrfs"]` and the saved folder is a read-only
subvolume in the snapshot subvolume); the broker deletes such a subvolume itself (the orphan
sweep at its start); the run's limits were enforced (a systemd scope with `MemoryMax`,
`TasksMax` and `CPUQuota` exists while it runs, a run that forks without end is stopped by
`TasksMax` with `EAGAIN`, the result's `unenforced` is empty, Landlock is `applied`, the run's
`/proc/self/status` shows `Seccomp: 2`, and the **sandbox's own** filter denies a Unix socket,
which the unit's filters do not; `UMask=0077` is inherited, so files a tool writes are 0600
there and 0644 on a dev host); the running broker has neither `--allow-unenforced-limits` nor
`--no-landlock`; the user, not root, can create and delete a subvolume in the home. **Who answers
the prompt.** A write grant goes through the broker's trusted prompt like any other, and nothing
grants without one: the test has a **test-only peer** (`tests/vm/peer.py`, built into the test
derivation only, never into the package, the module or the image), a client of the broker as the
user whose request handler is a shell's: it takes `ShowPrompt`, acknowledges it and answers
`AnswerPrompt` on **its own connection**, the only one the broker accepts (it denies every prompt
but the one it expects, so a run that fell back to "go ahead without undo" fails the test). There
is no flag, option or environment variable in `src/`, the module or the image for a broker that
grants without a prompt, and the peer is not a user-facing CLI. The same peer drives the one
sandboxed run through the installed broker that D32 (7) deferred (#174), because no program of the
package starts a run. The real shell's connection to the broker (it connects on first use, and the
kiosk has no key, so it asks nothing) and the GTK prompt under Cage are therefore not run in the
VM; the peer stands in, as decided. **The `btrfs`-marked tests**
(`tests/broker/test_snapshots_btrfs.py`) run in the VM too, as root (the count run equals the count
collected): they make their own loopback btrfs (which needs `CAP_SYS_ADMIN`), so "as the user on
the home" is what the broker run proves instead. CLAUDE.md says so. **They had never run**: the CI
gate always skips them. The first run failed: `test_a_folder_on_btrfs_is_snapshotted_read_only_and_put_back`
restored through the descriptor the snapshot had walked, and on btrfs a listing through it missed
the file made since, so the new file stayed. An undo opens its target again (the broker does), so
the test now does too; the production path was not wrong, and the VM's write run shows the new
file removed. The same reuse exists in the undo's rollback after a failed partial restore: #179.
Also found: the `BtrfsCli` lookup and the read-only delete, (4).

(8) *#174, the terminals.* A terminal of the installed shell gets its `PATH` from the shell, which
the package's wrapper has prefixed with store paths. On NixOS the terminal is a **login** shell run
under `env -i`, and `/etc/profile` sets `PATH` and `XDG_DATA_DIRS` from the system's profiles, so
the terminal sees the system's `python3` first; the VM test shows it (a terminal's `python3` is
not the package's interpreter, its `PATH` starts with the system's). The wrapper stays as D32 left
it.

(9) *CI and how the test is run.* (A manual dispatch runs the `nixos-vm` job only: the other jobs
are gated off it.) The test is **not run by CI on a pull request**: the hosted
runners have no KVM this repository can rely on, and a VM test under emulation is too slow to be
a test (the user's decision). Instead (a) every PR **builds** it without booting: the job
`kiosk-build` builds `.#kiosk-vm-test.driver` (the script checked by the framework, the node's
whole system, the peer) and `.#kiosk-image` (x86_64) on a runner of its own, with the token removal
and the pinned install action of the `nix` job and the user-namespace sysctl that repart's build
needs; the `nix` job evaluates both images and the driver for aarch64; the `checks` include the
image's eval assertions; (b) the job `nixos-vm` runs it on `workflow_dispatch` only, on a runner
with `/dev/kvm` (a udev rule makes it usable) and **fails, naming the cause**, where there is none;
(c) **the author runs it locally under KVM** and reports the result in the PR. For this PR: all
subtests pass in the container with `--device /dev/kvm` (about ten minutes of VM time over three
boots, warm store; the numbers are in the PR). To run it: `nix build .#kiosk-vm-test -L` on a
Linux host with KVM and `system-features = kvm nixos-test`, or the README's container, or
dispatch the job on a KVM runner. Cold download and the 40-minute budget of `kiosk-build` are not
measured on a runner.

(10) *Fold-ins and dispositions.* #156 (the shell must not spawn a broker): done, by the wrapper's
default and the service, and shown by the VM test. #174: the terminal's `PATH` and `python3` are
the system's because a login shell resets them (shown, with the shell's own `PATH` for contrast);
the sandboxed run through the installed broker is done. #73 (the real `systemd-run --user --scope`
path): done, (7), and closed with this evidence. #175: the unit sets no `PYTHON*` variable (what
`-I` ignores would not matter); the session's `LD_PRELOAD`, `GIO_EXTRA_MODULES`,
`GST_PLUGIN_PATH` and `GTK_MODULES` are the system's own, from the store, not the module's;
`toPythonApplication` and the double `GDK_PIXBUF_MODULE_FILE` stay open. #144 (the picker under
Cage): `xdg-desktop-portal` is in the image and its units report a dependency failure in the
journal (no `graphical-session.target` in a greetd session), so the picker's portal path is
unverified; the shell's picker is in-process GTK. #129 (hands-free capture): PipeWire is in the
image, the capture is not exercised in the VM (no audio device). D29 (9)'s per-workspace quota
("S27 may add"): not added. **Piper:** PLAN's "Piper on the host" cannot work as written (Piper
is a program the shell starts), so it is a recorded deviation: `services.tumbleweed.piper.enable`
adds it to a system that wants it, and the image does not (#178). The deferrals with issues:
aarch64 and Parallels boot (#177), Piper (#178), the rollback (#179).

(11) *Hidden entries of the home are denied as a class.* The kiosk runs `bash -l`; the user manager
reads `~/.config/systemd/user` **and** `~/.local/share/systemd/user` (units, drop-ins); the session
bus activates services from `~/.local/share/dbus-1/services`; `foot`, Sway, PipeWire and `bash` run
what their config files say; and `~/.nix-profile/bin` comes before the system on `PATH` (a planted
`passwd` in a terminal would take the password). A user-approved write grant on any of them runs
outside the sandbox at the next login or activation (even a drop-in that restarts the broker without
Landlock: the review reproduced it in the VM). A list of names cannot keep up with that, so the rule
is a class, in `deny.py` where the decision is made: **no grant, read or write, may be or be inside
any hidden entry directly in a home (`~/.<anything>`)**, on top of the named entries (which stay,
for their labels and because the XDG variables can move `.config`, `.local/share` and `.local/state`
out of `~/.`, where the class does not reach but the derived entries do). **A hidden entry that is a
symbolic link counts as its target** (dotfile managers link `~/.config`, `~/.local/bin`,
`~/.gitconfig` out of the hidden namespace; stow links `~/.config/nvim` *inside* a real
`~/.config`): at every check the rules read the names in the home and in each real hidden directory
(not `~/.cache`, and not `~/.local/share/Trash` of a home: what the user deleted holds links nothing
follows, a trashed link to `~/code/proj` must not refuse `~/code`, and it can be huge; a `Trash`
anywhere else, a relocated data home included, is walked), **four levels deep, and to eight
below the fourth through narrow directories only** (#203, below; a link at `~/.config/a/b/c/d` is
always found, `~/.config/a/b/c/d/e` only where `a/b/c` and `a/b/c/d` are narrow: stow folds a package at the highest
directory it can, so `~/.config/a/b -> ~/dotfiles/a/b` is the usual deep case, #180, and
`stow --no-folding` and plugin packs put links at level 4, #192); of `~/.local`
only `share`, `state` and `bin` are walked (as deep, counted from each: the rest is programs and
libraries) and its own direct children listed; a relocated XDG home is walked the same way.
Each directory is opened once with `O_DIRECTORY|O_NOFOLLOW` and listed through that descriptor, so
one swapped for a link after its parent was listed is recorded as a link and never scanned through
(#187). Only real directories are walked: a link is recorded as a form, and the links inside what it
leads to are not read (`~/.config/a -> ~/dotfiles/a` makes `~/dotfiles/a` protected whole, but a
link inside it is not followed). Only four levels, and not the name cap alone, because the cap
bounds the damage of a walk, not its cost or its meaning: a home that stays under 100,000 names can
still hold a few hundred thousand directories one level further down (Steam, browser profiles,
`node_modules`), and each decision would read them all. Measured per decision (`check` on built
rules, the service's `LinkCache` empty for the first and warm after; the same basis as the link
figures below), warm at three / four / five / six levels: a real developer home 4.3 / 7.1 / 18 / 29
ms (2,800 / 5,000 / 9,200 / 14,000 names); a fake heavy home (200 apps in `~/.config` with three
sub-levels, Steam with 30 games, 500 cargo crates) 4.9 / 23 / 29 / 41 ms (3,800 / 16,000 / 24,000 /
37,000 names); a fake `~/.npm/_cacache` (`content-v2/sha512/xx/yy/files`, 16,000 directories)
0.2 / 0.2 / 5 / **94 ms** (4 / 260 / 16,600 / **49,000** names): a 1 GB npm cache has 65,000
directories at level 5 and the files below them, so five levels would put a common home near the
cap and six over it, which refuses every grant. First decision (empty cache) at four levels: 13 ms
on the real home, 24 ms on the heavy one. Building the rules adds about 20 ms to each of these
(whole decision, build and check, at four levels: 24 ms real home, 59 ms heavy, against 21 and 42 ms
at three). 95,000 names in one level-4 directory: 35 ms; 120,000: the scan fails at the 100,001st
name after 29 ms and refuses the home. 1,000 links: 267 ms first, 12 ms warm; 4,000 links: 1.1 s
first, 50 ms warm; the same at three and four levels (the links are at level 3 and resolved once).
**Levels 5 to 8 (#203).** The walk goes on below level 4 into the places that are narrow, and
nowhere else. Levels 1 to 4 are read exactly as before, every directory, with the caps below
that refuse the home. Below level 4, to **level 8**, a directory's own names are read always
(a plugin manager's `start/` holds hundreds of links) but **its subdirectories are entered only
if no directory above it, from level 3 on, has more than 24 real subdirectories** (`_MAX_FANOUT`,
`_GATE_FROM`). What a cache looks like is its width, not its name: npm's `_cacache/index-v5` (level
3 below `~/.npm`) has 256 directories and `content-v2/sha512` (level 4) has 256, each with 256 below,
cargo's `registry/src/index.*` has a directory for each crate, Steam a folder for each game,
`node_modules` one for each package, and lazy.nvim's `lazy/` one for each plugin. What a config tree
looks like is narrow: `nvim/pack/<x>/start`, `nvim/lua/kickstart/plugins`, a CrossOver bottle
(`drive_c` has a handful). No name is listed, so nothing is a hole by name (a list of cache names
would be one, and `CACHEDIR.TAG` does not help: npm writes none). Levels 1 and 2 are exempt from
the width (`~/.config` has a hundred apps, `~/.var/app` a flatpak each); 24 is where the real
home measured below stops growing (16 and 24 read the same 3,100 names; 32 reads 6,500 and runs a
tree out of its share).

*The hole by size, exactly:* a directory at level 3 or deeper with more than 24 real
subdirectories closes the deep walk **below its children** (their own names, level 4, are read as
before). Example that is missed: `~/.config/tool/plugins/<30 directories>/<x>/link` (the 30 are
read and a link directly in one of them is found, `<x>` is not entered). A link in a directory with
more than 24 directories of its own at level 5 or deeper is found (its own names are read); a
link inside one of those 24+ is not.

*Budgets, and the first budget here that does not fail closed.* Every other cap in this walk
refuses the home when it is passed (a home that cannot be checked is not guessed at). **This one
does not, on purpose**: levels 5 to 8 are coverage that did not exist before #203, so a home that is
decided today must be decided the same way after it, and running out of the deep budget can only
leave a link unfound, which is exactly where #201 stood. So the deep walk has counters of its own
and never touches `_MAX_ENTRIES` or `_MAX_LINKS` (levels 1 to 4 are counted as before, so a home at
90,000 names there with any deep tree below still passes, tested): names read below level 4 are
**not** counted in `_MAX_ENTRIES`, nor deep links in `_MAX_LINKS`. The shares, each stopping only
what it covers. *Names:* for each directory at level 3 (`_MAX_DEEP_PART`, 4,000: `~/.config/nvim/pack`)
inside each at level 2 (`_MAX_DEEP_APP`, 8,000: `~/.config/nvim`), both one level lower under
`~/.local`, whose apps live one level deeper (`~/.local/share/nvim/mason` and `/site` are separate
apps, as are `~/.local/share/wineprefixes/<prefix>`: a heavy mason install, which sorts before
`site`, spends mason's share and not `site/pack`'s, and the third of three Wine prefixes still has
its own); a relocated XDG home is keyed like `~/.config`, one level higher, which shares prefixes
there. For each hidden directory of the home `_MAX_DEEP_ENTRIES` (20,000), for the home
`_MAX_DEEP_HOME` (100,000). *Links:* `_MAX_DEEP_APP_LINKS` (256) for each directory at level 2 under
any hidden directory (`~/.local/share/icons`: an icon theme has 300 links in each directory, and
several themes together stop at 256 there, not at the share of `~/.local`),
`_MAX_DEEP_HIDDEN_LINKS` (1,024: two link-heavy apps, flatpak exports and an icon theme, fit) for each
hidden directory, `_MAX_DEEP_LINKS` (2,048: what the
`LinkCache` is made room for, with `_MAX_LINKS`, so that a second scan resolves none) for the home.
A runaway tree costs its own part
first, then its app, then its hidden directory; a huge tree in `~/.cargo` leaves a link in
`~/.config/nvim` found (tested), and so does a 160,000-directory narrow tree beside it. Past a share
the deep walk **stops there and nothing is refused**: what levels 1 to 4 found and the deep links
found before stay, the journal gets one WARNING naming the directory, the home is not unchecked. A
directory that cannot be opened or listed below level 4 is skipped and logged, not refused (above
it, it still refuses the home). *Order and determinism:* a directory takes part in a share **all or
nothing** (read in full, or if its names do not fit, not at all and the walk stops), and the hidden
directories of the home and the children of each directory are walked **sorted by name**, depth
first. That fixes what a share buys, for the same tree, whatever order the file system lists in or
how big an unrelated tree grows in another app or hidden directory, so a decision with a cold
`LinkCache` and one with a warm one agree (tested at level 6, with a cap hit, with the listing
reversed, and for two hidden directories in both orders). Breadth first by level would also spread
a share evenly inside one part, but needs a descriptor open for every directory of a level; the
shares keep a tree from starving anything outside its own part, and inside one part a big tree can
leave its later (sorted) siblings unread: the walk is depth first and in name order, not breadth
first. One order is not by name only: below a directory `drive_c`, `users` is read first, so that
`Program Files` and `windows` cannot spend the share of a Wine prefix before the user folders (it
changes the order, nothing is skipped).

*The broker's own trees are not walked, at any level (#211).* A sandboxed tool's `/workspace` is
`<data home>/tumbleweed/workspaces/<TaskId>`, level 4 of `~/.local/share`: on main a tool could
`ln -s ~/Documents /workspace/evil` and make `~/Documents` ungrantable, or plant 4,097 links and
lock the whole home (an untrusted writer failing closed). `BrokerConfig.deny_context` now names the
workspaces directory, the broker's data directory (grants, tool blobs, snapshots, audit log) and a
btrfs snapshots directory in `DenyContext.unscanned`, and `_descend` never opens them, at any
level. They are located from the configuration (so a relocated `XDG_DATA_HOME` is followed), by path text
and by identity (device and inode, taken at each check and compared with each directory the walk
opens): a data home named through a symlink is still matched, and a directory that merely is
called `tumbleweed` elsewhere is walked like any other (both tested). The other directories of Tumbleweed under the walk (`<data>/tumbleweed/shell`
history, speech models; `<state>`) are written by the shell and the broker, not by a sandboxed tool,
which sees only its `/workspace`, `/tmp` and read-only `/inputs`, so they are walked as before. This
is the one intended change to levels 1 to 4 of this PR. The `LinkCache` and the Wine rule are
unchanged and work at any depth (a CrossOver bottle's `drive_c/users/<u>/Documents -> ~/Documents`
at level 6 is left out like `~/.wine`'s; `AppData` there is a target). Of Bottles only the native
`~/.local/share/bottles` install is covered (level 7); the Flatpak one, `~/.var/app/
com.usebottles.bottles/data/bottles/bottles/<b>/drive_c/users/<u>`, puts the user folders at level
10.

*Cost* (per decision: `check` on built rules, warm `LinkCache`, min of 15, the basis of the figures
above; building the rules adds about 20 ms to each, and a first decision with an empty cache costs
about 9 ms more on the real home; main versus this change; names read at levels 1-4 / below): this
host's real home (5,049 names, a 1 GB `~/.npm`, Gradle, nvm) 7.4 against 12.1 ms (+4.7; 3,102 deep
names); npm `_cacache` in the full shape (256 x 256 directories) 0.4 / 0.5 (270 / 0: not entered);
cargo registry with 1,500 crates 1.2 / 1.3 (3,016 / 0); a Steam library (30 games, `compatdata`
prefixes) 0.3 / 0.4 (74 / 0); 40 flatpak ids 1.2 / 3.4 (372 / 1,401); lazy.nvim with 80 plugins 0.8 /
0.9 (571 / 2: closed at `lazy/`); 800 `node_modules` packages under `~/.config/tool` 4.6 / 4.9
(3,212 / 0: closed at `node_modules`); a CrossOver bottle 0.3 / 0.5; and the worst case the gates
allow, a narrow tree of 160,000 directories (20 at each level) under one app, 4.3 / 19.5 (8,431 /
8,001: stopped at the app's 8,000, one WARNING per part, the nvim pack link beside it found). No
home was refused or hit `_MAX_ENTRIES`. The ceiling of the deep walk is 20,000 names for a hidden
directory, about 35 ms, and 100,000 for the home. The cost is a few milliseconds on a home with
nothing in the deep levels, and what the share of an app allows in the worst case. Mutants the tests
kill: the width gate off, `>=`, one level too late or early (2, 3, 4), the depth 7 or 9, each cap
failing closed instead of stopping, deep names or links counted in the global caps, each share
missing or not reset (part, app, hidden directory, home; names and links), the stop not reaching
the siblings, hidden directories or children unsorted, the link cache sized for the shallow links
only, the broker's trees walked.

Four levels is where the cases #192 names are: stow `--no-folding` trees
(`~/.config/nvim/lua/plugins/x.lua`), vim packs (`~/.vim/pack/<x>/start/<plugin> ->
~/code/plugin`). Wine's user-folder links (`~/.wine/drive_c/users/<u>/Documents -> ~/Documents`,
and Desktop, Downloads, Music, Pictures, Videos, Templates: winecfg makes them in a stock prefix)
are also at level 4, but lead to the user's files, so they are **left out** like `z:` (below),
only for a link **named as Wine names them** (`Desktop`, `Documents`, `Downloads`, `Music`,
`Pictures`, `Videos`, `Templates`, and the older `My Documents`, `My Music`, `My Pictures`, `My
Videos`; compared folded, they are Windows names), directly in `<prefix>/drive_c/users/<u>` where
`<prefix>` holds a real `dosdevices` directory (a link or a file is no marker), **and whose own
target text (one hop) is a home or a visible folder directly in one**. By location, name and target
together, never by target alone: a rule that left out links to the home's folders would drop
`~/.config/autostart -> ~/Desktop` and let a `.desktop` file written there run at login (a hidden
link elsewhere to `~/Desktop` still protects it, tested). Any other link in the user directory is a
target as any other: `AppData -> ~/dotfiles/wine-appdata` is where Windows programs read plugins
from, and Wine runs the `Startup` items of the prefix at boot. The one hop, not the fully resolved
target, because a home's folders are often links themselves (`~/Documents -> /data/Documents` on
another disk): Wine's link to `~/Documents` is dropped, and the folder, its files and `/data` stay
grantable. A chain such as `Desktop -> ~/vis -> ~/.config/secret` is dropped as a link, which is
acceptable: only the user builds such chains, and the hidden end is refused by name whatever is
dropped. A folder that Wine links to a place outside the home as text
(`XDG_DOCUMENTS_DIR=/data/docs` is written into the link as it is) stays protected, which fails
closed. Not walking a prefix's `drive_c` at all would also work and save its names, but would drop
links in it that three levels already saw; the exception is the smaller change. **Not covered (a
link there leaves its target grantable):** a link at level 9 or deeper; one at level 5 to 8
below a directory with more than 24 subdirectories at level 3 or deeper (the hole by size above:
`~/.cargo/registry`, `~/.npm/_cacache`, `node_modules`, a Wine prefix's `drive_c/windows` are
the trees that rule is there for, links nothing in practice makes there); one in a deep tree that
used up its share (names: 4,000 in a directory at level 3, 8,000 at level 2, one level lower
under `~/.local`, 20,000 in a hidden directory, 100,000 in the home; links: 256 in a directory at
level 2, 1,024 in a hidden directory, 2,048 in the home); nor a link inside
what a link leads to; nor `~/.cache` and the Trash. (`~/.config/nvim/pack/<x>/start/<plugin>`,
`~/.local/share/nvim/site/pack/<x>/start/<plugin>`, kickstart's `lua/kickstart/plugins/x.lua`, a
stow `--no-folding` package, and the user folders of a CrossOver or PlayOnLinux prefix at
`~/.cxoffice/<bottle>/drive_c/users/<u>`, and a native Bottles one, are covered since #203.) **The name cap counts every name read, regular files at the deepest level too** (not
counting them would leave a directory with millions of files unbounded, and the deepest level is
where most names are: the cap measures `readdir` work, which is what it is for). **Each link found
costs a resolution of its target, about 0.4 ms, so the form of each is kept across decisions** in a
`LinkCache` the service holds (with its `SkipLog`), served only while the link's and the target's
`lstat`/`stat` signature (device, inode, change time) and the **route** of the target are the ones
it was resolved under. The route is where the link really leads with every link on the way resolved,
the whole chain (home-manager's `mkOutOfStoreSymlink` makes `~/.config/nvim -> store -> store ->
~/dotfiles/nvim`): `realpath` of the directory that holds the first hop's target, looked up once per
decision for all the links in it, and of the whole if that target's own name is a link, so a link in
any component counts. It is what a moved repository changes: a repository moved with a compatibility
link left behind (`mv ~/dotfiles ~/repos/dotfiles; ln -s repos/dotfiles ~/dotfiles`) keeps the
link's and the target's inodes and times and changes only the route, and a form served after it
would not protect `~/repos`. The cache holds at most `_MAX_LINKS` (4,096) links for each home of the
rules, as the context lists them, not counting the spellings of one (a home reached through a link,
`/home -> /var/home`, is one) (so two homes do not thrash it; the bound is of the homes present, not
`_MAX_HOMES`, because an entry costs 7 to 14 KB, a pydantic `FsIdentity` per component of each
chain: 29 to 57 MB for one home at the cap, 115 to 230 MB for four, where a real home has a few
hundred links and a few MB), evicts the oldest inserted first (FIFO, not LRU), and never keeps a
dangling link. **The cache assumes that a rename updates the target's change time**, as Linux local
file systems do; a FUSE or NFS mount that does not, or a bind mount laid over an ancestor of a
target (which needs root), could leave an old directory's identity served, until the link's or the
target's signature changes for another reason or the service restarts (the route, which is
`realpath` and not a cached value, still catches a moved directory that leaves a link behind). Link
paths are logged with `%r`, so a control character in a name cannot forge a journal line. The link
cap is 4,096 because cursor themes put 70 to 150 alias links each at level 3 (about eight of them,
or a big recursive home-manager tree, would pass 1,024). With 1,000 links at level 3 (home-manager's
`recursive = true`, cursor themes under `~/.icons`) a decision cost about 0.25-0.5 s before and
12-15 ms after; with 4,000 links, 1.1-1.9 s for the first and 45 ms after (the first decision after
the service starts, or after a link changes, still pays). A refusal by a link's target is logged by
the journal with the link (INFO, never in the refusal text). The cost grows with the names. Earlier
measurement (three levels, whole scan with the rules built; the four-level, per-decision figures are
above): on a fake home (200 apps in `~/.config`, Steam and flatpak trees under `~/.local/share`,
8,500 names reached) 18 ms per decision, against 9 ms before; on a real developer home (2,800 names
reached) 7 ms against 3 ms; first read cold from disk, 70 ms once. **A link whose target is, or
contains, the directory the link is in or a home of the rules protects nothing meaningful and is
left out** (and so is a Wine user-folder link, above): Wine's `~/.wine/dosdevices/z: -> /` (also
`~/.cxoffice/<bottle>/dosdevices/z:`) would make every path inside a protected target, and every
grant would be refused; the link is named once in the journal (a WARNING through the `SkipLog`, the
path in the journal only), the other links of the prefix (`c: -> ../drive_c`) are kept; the same
rule also leaves out an odd link a user made on purpose, such as `~/.config/foo -> ~` (logged the
same way). The same holds for a target that contains **any** home of the rules, not only this one:
every home is the same user's, and an ancestor of any of them would refuse everything in it; a link
to a sibling of another home is kept. A request that is or is inside a target is refused, by
identity and by text, so a link made after the broker started is caught; a stored grant is compared
by the targets' text; a **dangling** link refuses the text of its target (made absolute against the
link, normalised, its existing prefix resolved), which a grant could otherwise create. **The
target's ancestors are refused too**, as for a named entry (the review: a write grant on
`~/dotfiles` reached `~/.gitconfig -> ~/dotfiles/a.txt`, a grant being a tree): the cost is the same
as for `~`: any directory that holds the target of a scanned link is blocked along with its
ancestors (`~/.local/bin/tool -> ~/code/tool/bin/tool` blocks `~/code/tool/bin`, `~/code/tool` and
`~/code`), so a dotfiles repository cannot be given whole. `~/.local/bin` is also a named entry.
Every name is read, names only (no `stat` per entry), and the caps are **100,000 names and 4096
links** per home and check (a stow user has dozens of links, one per app; earlier measurement at
three levels: a home with 95,000 names in one hidden directory, just under the cap, 53 ms per
decision, about 0.55 ms per thousand names, and one over the cap fails fast, at 28 ms; at four
levels 35 and 29 ms, per decision, above. Only `~/.cache` and the Trash are skipped, being what the
freedesktop specifications make disposable; a list of high-volume directories (`~/.ccache`,
maildirs) would be a hole by name, so a maildir or ccache tree that passes the cap locks the home,
the journal names the directory, and the user moves it out of the hidden namespace); a home over a
cap or that cannot be read **refuses every request inside it** (fail closed, `UNCHECKED_HOME`); the
names directly in the home count towards the 100,000 too. **Three cases are skipped, not refused,
and every one is of a directory the user does NOT own:** a hidden sub-directory that cannot be
searched (`EACCES` and no `x`: a root-owned `~/.docker` from `sudo docker login`); one that cannot
be listed (`EACCES`) and is not writable by the user (root's `0750` or `--x`: no link of the user's
can be made in it); and one that is a broken FUSE mount of another user's (`EIO`, `ESTALE`,
`ENODEV`, e.g. `allow_other`). Only the owner can change such a directory, so a link of the user's
cannot become live in it behind the check; **the one place where what the user can still reach by
name is scanned all the same is `~/.local`:** a skipped `~/.local` that can be searched (root's
`--x`) has its `bin`, `share` and `state` scanned by name (the walk of each as deep as below, a link
standing in place of one of them is root's and is not followed out), as they belong to the user and
a link in them is theirs. A directory that fails at the **open** (`EIO`, `ESTALE`, `ENODEV` from a
broken FUSE mount) is judged like one that fails at the listing: skipped if `lstat` of its name,
never followed, says it is another user's, the home refused otherwise. A home path that is not a
directory has nothing to check. Ownership is the uid `fstat` reports, which a FUSE file system
chooses itself (sshfs with `idmap=none` shows the remote's uids): a mount that claims to be another
user's is skipped, which is the one place this rule can be wrong, and only where the user mounted it
so. It is judged by `fstat` and `faccessat` of the directory that was opened without following a
link (`O_NOFOLLOW`; a directory replaced by a link since is not scanned through, and is never
skipped), and by what it leads to for the home and a relocated XDG home, which may be a link. A
directory that cannot be read is examined through an `O_PATH` descriptor where the system has one
(Linux); without (macOS) by `lstat` of its name in its parent (the same race class as a swap between
two scans), as before #187. `ENOTCONN` is not a skip: a dead mount cannot be `fstat`ed, so it fails
closed whoever mounted it. Each skip is logged once by a `SkipLog` the service keeps for its
lifetime (a rules object is built per request), naming the directory, and logged again if the home
recovers and fails again (1024 messages at most, then one line saying the rest are not logged, said
again once room was freed; a lock, as worker threads and the event loop both scan).  **A directory
the user owns is never skipped** (issue #181): a mode `000` directory, a mount of their own failing
with `EIO`, or any dead mount (`ENOTCONN`: it cannot be `stat`ed, so no owner can be shown) refuses
the whole home, because `chmod` or a remount makes a link inside live again, one the skip had not
followed. The cost: a user's own locked or broken directory blocks grants anywhere in that home
until it is fixed (`chmod u+rwx`, `fusermount -u`), and the journal's WARNING names it. **Fail
closed:** any sub-directory the user owns, or can write, that cannot be listed (also with `x`, `r`
missing: a link inside can be followed by name and cannot be listed), an unreadable home, and any
other error. **What each place shows:** the model and the user see only the fixed text "the path is
inside a protected location" (the refusal names the rule, never a path, and an unchecked home's
entry is the fixed `home whose links are unchecked`); the audit log has the kind of the refusal
(`reason: static_deny`); the journal has an INFO line with the deny rule's label and relation for
every static-deny refusal, and, for an unchecked home only, a WARNING that names the directory (once
per directory). Each decision or selection reads the homes once (`DenyRules.listed()`), not once per
stored grant. **Not covered:** a link more than eight levels below a hidden directory, or below a
wide one (D33 (11), #203), and links inside what a link leads to. The one file-system read of the otherwise pure decision is that listing. `~` itself
was already refused as the ancestor of those entries. Ordinary places (`~/Documents`,
`~/Pictures/x`, a `.hidden` inside a project) are unaffected. The cost: a tool cannot be given
`~/.config/<its own>` to keep settings in; its files go in its workspace (D7), and a user who wants
a dotfile changed does it in the terminal. Tests: every probe path of the review, a stored grant,
ordinary places, and the VM test, where a shell that would say yes to each is never asked and
nothing is granted. Not covered (follow-ups if wanted): `~/.local/lib/python*/site-packages` is a
hidden entry and so refused; `~/bin` is **not** hidden but Debian's default `~/.profile` puts it on
`PATH`, so it is a named entry (`HOME_DENY`); a **relocated** config, data or state home
(`XDG_*_HOME` outside a hidden entry) is itself a deny entry, with what is in it (the class does not
reach it); `~/Library/LaunchAgents` (macOS login items) is not covered: macOS is not a broker target
for the kiosk and `Library/` has its own named entries; paths outside a home (`/etc`, a mount) are
the system list's. The module also refuses a `settings` attribute named like a secret and a
`key_file` in the store (or a link into it: `/nix/`, `/run/current-system`), because the store is world-readable. The `btrfs` program the broker uses is the wrapper's store path on Nix; elsewhere a lookup is used only if every part of the resolved way is root's alone (see (4)).

(12) *Ending the kiosk session.* Cage asked to stop (SIGTERM, which is what `pkill cage` sends
from the second console, the README's way out of a hung shell) waits for its child, and the shell
waits for the compositor: nothing ends and the screen is black (found in review, reproduced in the
VM). Cage is therefore not `exec`'d by the session command: the launcher runs it as a child, and
on TERM or HUP, or when it sees Cage waiting for its child on three samples a second apart (`/proc/<pid>/wchan` is
`do_wait`, which Cage reaches for good only after being asked to stop; one sample may be a reaped
helper; the launcher logs a warning once if the kernel gives no symbolic `wchan`, and the
recovery is then `loginctl terminate-user`), it ends the session's processes (parents first, then `SIGKILL` after a 5 s grace for what is
still alive, so a hung shell is not left in the old session; a pid is signalled only if its start
time is the one recorded, so a reused pid is never hit; parents first, so
that the session script does not start `foot` against a compositor that is going away; it also
skips `foot` after status 143 or 129) and then Cage. The VM test SIGTERMs Cage and expects the
greeter within 30 s. (The launcher's own TERM/HUP trap is defence in depth for the parents-first
order: the launcher leads the console's foreground process group, so its death hangs Cage up
anyway, and the subtest that TERMs the launcher alone proves the outcome, not the trap.) The last resort remains `loginctl terminate-user <user>` (README). The
greeter's `--cmd` is the kiosk (no `--remember-session`): Enter at the password starts the
kiosk, never the session chosen last.

**Consequences.** There is one real place where the whole security story runs, and CI is told when it
stops being true. The image is a kiosk with a password chosen at its first boot and no network service: it is a
development and demo VM, not a hardened appliance (the user can open a terminal by design, I1). The
real-hardware bring-up (drivers, secure boot) is out of scope (PLAN backlog).

## D34 — The reply deadline stands still while the user decides on a prompt, within a budget (2026-12-06, accepted)

**Context.** `reply_timeout_seconds` (120 s) covers the whole reply, tool calls included, and
`request_access` (D26) and `connect_tools` (D31) wait up to the broker's `PROMPT_WAIT` (150 s, D25)
for the user. A slow decision failed the reply (#155), although the person was the one taking the
time and the broker already bounds the prompt.

**Decision.** (1) *Pause, not a longer deadline.* A tool registered with `waits_for_user=True`
(`request_access`, `connect_tools`; it must also give its own `timeout_seconds`, which bounds one
wait) runs with the reply's deadline held still: when it starts the deadline moves out by
`min(budget left, the tool's timeout)`, and when it ends the deadline is set to the original plus
the time actually used. Model time and every other tool still count in full, and the unused part of
the extension is never kept, so a short prompt does not buy the model extra time. A fixed longer
reply timeout was rejected because it would let a hung model run as long as a prompt may; a separate
budget for the tool alone was rejected because the reply deadline would still fire around it.
(2) *Bounded in total.* `AgentLimits.prompt_wait_seconds` (default 300, at most 1800, half an
hour: longer is a stuck reply, not a decision; 0 turns the pause off) is the most the deadline stands still in all, over every prompt of one reply. When it is
spent, waiting counts against `reply_timeout_seconds` again, so a reply lasts at most
`reply_timeout_seconds + prompt_wait_seconds` and a model that raises prompt after prompt cannot
hold a reply open (each prompt is also bounded by the broker, I9). The default is two prompts at
the broker's longest wait. (3) *Cancel.* The pause does not touch cancellation: the user's cancel
cancels the reply task and the pending wait with it (tested). (4) *No new trust.* The prompt, its
decision and its timeout stay the broker's (D25); this only changes which clock the agent counts
the wait on. **Tests** run on a virtual-time event loop (`tests/agent/test_reply_deadline.py`): a
reply survives a prompt longer than the reply timeout; a non-prompt wait still times out; the
deadline is pulled back when a prompt ends early; one prompt and several prompts are cut off at
exactly `reply_timeout + prompt_wait`; cancel works mid-prompt; a registration test pins which
tools pause. **Consequences.** A reply with prompts can take up to `prompt_wait_seconds` longer than
`reply_timeout_seconds`; the UI shows no difference (it waits for the reply either way).

## D35 — A reply that ends takes its prompts down: `cancel_prompts`, and a late Allow grants nothing (2026-12-06, accepted)

**Context.** When a reply ended by cancel or timeout while a trusted prompt was pending (#189, found
in the review of D34), the agent stopped waiting, but nothing told the broker. What happened, read
from the code before the change: the agent's `connection.call` is abandoned on the agent's side only
(no cancel frame exists), so the broker's handler of `request_grant` kept waiting in
`ShellPrompts.ask` until `prompt_timeout` (up to 120 s), the shell kept showing the prompt, and an
Allow in that time was a valid `answer_prompt` from the right connection: the broker issued the
grant (a `task` grant stays for the task's next reply), and the response went to a caller that no
longer listened. A *closed connection* was already handled: `detach` denies what waits for it and
the handlers are cancelled with the connection.

**Decision.** (1) *The agent says the reply is over.* A new request `CancelPrompts(task, run)`
(`ipc/prompt_messages.py`, answered `PromptsCancelled(count)`, served by the broker only) is sent
when the reply's driver ends without finishing (cancel, timeout, any failure) and a task exists
(`TaskSession.abandon_reply`; a chat that never used the broker sends nothing and does not connect).
It is fire-and-forget on the link's loop (`BrokerLink.submit`), so a cancelled reply does not wait
for it. A broker that does not answer changes nothing: its own timeout still bounds the prompt (I9).
Per-tool cancel was rejected: it would miss `run_code`'s no-undo prompt and the next prompt of a
reply, and the reply driver is the one place that knows the reply is over. Broker-side detection of
an abandoned request was rejected: the broker cannot tell an abandoned call from a slow one, since
the wire has no cancel frame; the connection-closed case is covered already. (2) *What it takes
down.* `ShellPrompts.cancel(owner, task, run)` ends the waiting prompts of that owner for that task
and run, and a crossing prompt (`connect_tools`) of that task, whose run is the broker's own: the
waiting `ask` returns `Denied(request_cancelled)`, the shell is sent `close_prompt`, and the prompt
is no longer in the waiting set, so a late `answer_prompt` is `unknown_prompt` and a grant is never
issued. (3) *Audited as what it was.* `request_cancelled` goes through the existing denial path: the
`GrantDecision` says `denied` with reason `request_cancelled` and the model-side text is fixed; a
cancelled crossing is a refused connection with reason `crossing_cancelled`. It is not
`user_denied`: no user decided. (4) *Isolation.* The cancel is for a task the sender owns
(`unknown_task` otherwise: another connection's cancel is refused and its prompt stays), and the
waiting set is looked at under the sender's owner, task and run only: another task's prompts, and
another run of the same task, are untouched. (5) *A cancel can arrive first.* The two requests
travel in order but their handlers run concurrently, so the cancel can find nothing yet while the
prompt's request is still being checked. The run is therefore remembered for `PROMPT_WAIT` (150 s when this was
written, 275 s since D37; the longest a
request can be on its way; at most 32 per connection, dropped with the connection)
and a prompt for it asked in that time is denied without being shown. A `RunId` is new for every
reply, so the memory never denies a later reply. The crossing prompt, whose run is not the
requester's, is not remembered, and needs no memory: `connect_tools` runs without an `await` from
its handler's first step to the registration of its prompt, and handlers start in frame order, so
the cancel that was sent after it always finds the prompt waiting. (6) *An answer that wins the race
stays.* An Allow taken before the cancel is a grant, as before: the user did decide, and the cancel
only ends what is still waiting. (7) *The task ending takes its prompts too.* "New session",
`start_task` and `end_task` end the task at once, so a later `cancel_prompts` is refused as
`unknown_task` and the agent may not send one. `_apply_ended` therefore calls
`PromptInterface.task_ended(owner, task)`, which ends every prompt the task has waiting, of any run,
as `Denied(task_ended)` (a cancelled or ended crossing is `crossing_cancelled`), sends
`close_prompt`, and refuses a late answer. Owner-scoped like `cancel`. (8) *A crossing prompt cannot
be scoped to the run.* A `connect_tools` request carries no run, so the prompt has the broker's own
`RunId`, and `cancel` ends the task's crossing prompts whatever the run. A cancel for reply R1 could
thus end a crossing prompt of R2 only if R2 asked within the milliseconds the fire-and-forget cancel
is in flight; the result is a denial (the safe side), and widening `ConnectTools` with a run for it
was judged not worth a wire change. (9) *Closed reasons, and a cancel that beat its prompt (#199).*
`Denied.reason` is `DenialReason` (`broker/prompts.py`), a closed `Literal` matched exhaustively
where the model's fixed text and the crossing's audit reason are chosen. The serialized values are
the ones the log has always carried (`GrantDecision.reason` stays free text, since it also holds
refusal kinds and rate limits); one value is added, `cancelled_unshown`: the prompt of a run that
had already been cancelled, denied before it was shown (5). The model-side text is that of
`request_cancelled`. For a crossing, `cancelled_unshown` cannot happen (its prompt's run is the
broker's own `RunId.new()`, never remembered as cancelled) and is matched only so the match is
exhaustive; it would audit as `crossing_cancelled` like `request_cancelled`. Rate-limit reasons are
likewise a closed `RateLimitReason`, matched exhaustively, with the same audit values. A prompt that was shown and then
cancelled keeps `request_cancelled`, so the log tells the two apart without a new audit field.
Left as they are: the crossing scope (8), for the reason given there; and `prompts_per_window`,
which still counts a prompt that is cancelled or denied before it is shown: a refund would make
the limit depend on the cancel, and the limit exists to bound what asks for the user's attention,
so a cancel-and-ask loop must not reset it. Revisit if users hit the limit after cancels.
**Tests.** `tests/broker/test_prompt_cancel_direct.py` (`ShellPrompts` by itself: owner, task, run,
crossing, the remembered run, its bound, detach and expiry), `tests/broker/test_prompt_cancel.py`
(real daemon and `FakeShell`: close sent, audit reason, late Allow refused and no grant row, another
connection refused, answer before cancel unchanged, connection loss, a task ending, a crossing
cancelled or ended) and `tests/agent/test_abandoned_reply.py` (the whole chain: a user cancel, a
reply timeout and a new session mid-prompt, a finished reply, a chat with no broker).
**Consequences.** One more request in the broker's set (`cancel_prompts`); `PromptInterface` gains
`cancel` and `task_ended`. The shell's prompt UI goes away at once when its reply or its task does,
instead of up to 120 s later.

## D36 — The Linux CI job runs the suite as three slices of test files, each with its own limit (2026-12-06, accepted)

**Context.** One job built the image and ran the whole suite. On main on 2026-12-06 it took 28, 36,
38, 38.5, 40 and 29.5 minutes against a 45-minute limit (the limit was 30 until #169 cancelled
passing runs). In the slowest run (38 min) the checkout, `uv` and Docker-context steps took 14 s,
the image build about 1.5 minutes, the smoke, format, lint, mypy and import-contract steps about 2.5
minutes, and `pytest` 36 minutes (15477 passed, 32 skipped). #185 had already removed a duplicate
run of the linux and gtk tests, and the suite keeps growing.

**Decision.** (1) *Slices, not an image cache.* The image build is under 2 minutes, so a cache would
save little, and a cache restored into a run could change what is tested (#185's reason). The
`linux` job is a matrix of `shard: [1, 2, 3]`, `fail-fast: false` so that one failing slice does not
hide the others, each with `timeout-minutes: 30`; each builds the image and runs
`scripts/test-linux` with `TUMBLEWEED_SHARD=I/N`, where N is `strategy.job-total`, so the matrix
list is the only place in the workflow that writes N. (2) *The partition.* `--shard I/N`
(`tests/plugins/shard.py`) keeps the tests of the files assigned to slice I. Whole files keep module
fixtures and parametrized families together. A file named in `tests/plugins/shard_table.py` goes to
the slice the table says; any other file, including every file added since the table was made, goes
to `zlib.crc32(path) % N + 1` (the builtin `hash()` is salted per process), so the partition is
complete whatever the table holds and needs no shared state. A malformed spec, even an empty one,
and a slice that selects no test are usage errors, so a typo is never a green run that tested
nothing. *What the table bought, honestly.* The hash alone already fit the limit: two runs on #214
gave pytest times of 938, 361 and 674 s, then 740, 568 and 709 s, for slices 1 to 3. The same files
in the same slices differed by up to 57% between the two runs (slice 2, with identical tests), so
run-to-run noise on the runners is about 25%. The table, built by `scripts/shard_table.py` (standard
library only) from the per-file durations of the second run (summed per file and packed longest
first into the lightest slice, slice 1 starting 150 s behind for its extra checks), predicted 668 s
per slice and measured 668, 725 and 843 s, jobs of 13:06, 14:08 and 15:24. That is a
slowest-to-fastest ratio of 1.26, against 2.6 and 1.3 for the hash alone (the second run's ratio was
within the noise), and about 2 to 4 minutes of headroom on the slowest job, which is what it is for.
**Refreshing the table:** `scripts/linux-checks` passes `--durations=0 --durations-min=0.05` on
every sliced run, so download the three Linux job logs of any recent main run (`gh api
--allow-escape-sequences repos/<owner>/<repo>/actions/jobs/<id>/logs`) and run `uv run python
scripts/shard_table.py --slices 3 --prelude-seconds 150 <logs>`. Do it when the slowest Linux job
passes about 22 of its 30 minutes, or when the slowest slice stays above 1.4 times the fastest
across several runs (one run is inside the noise). Changing N needs a regenerated table, from the
same logs with the new `--slices`. A row for a file that no longer exists fails
`tests/test_shard.py`; deleting or renaming a stale row by hand is fine (the file falls back to the
hash). (3) *The guard.* `tests/test_shard.py` collects the real suite whole and as each of the CI's
slices and fails unless the slices are disjoint and together are exactly the whole, and unless
`ci.yml`'s matrix is exactly `1..N` and passes `matrix.shard/strategy.job-total`: a test cannot fall
out of CI without a test failing: the partition of the real suite is checked for every slice, and
the `ci.yml` checks in the macOS and `nix` jobs (they need a checkout, which the image lacks; both
set `TUMBLEWEED_REQUIRE_WORKFLOWS=1`, and a test fails if either stops). (4) *What runs where.*
Every slice runs the bubblewrap check and its tests under `TUMBLEWEED_CI=1`, so the skip guard
(`tests/plugins/host.py`) holds in all of them; the Docker-context step and the once-only checks
(smoke and Landlock tests, ruff format and check, mypy, import contracts) run in slice 1 only.
Coverage is reported, not thresholded, so a slice's report covers its files only.
`scripts/test-linux` for developers runs everything unless `TUMBLEWEED_SHARD` is set. (5) The `nix`
job still runs the whole suite in one job. **Consequences.** The macOS jobs' limit went from 30 to
40 minutes: Python 3.12's run took 28 (pytest 1580 s), the same growth, and they are not sliced.
Each job's name changed (`Linux 1/3 (...)`); main has no branch protection, so no required check
moved. The table goes stale as tests are added (new files are placed by the hash, so nothing is
lost, only balance); refresh it as described in (2). The guard covers both paths.

## D37 — A prompt that waited behind another gets its own full time from when it is shown (2026-12-06, accepted; amends D25, D34 and D35 (5))

**Context.** #145: a prompt's deadline (`expires_in_ms`, D25) started when the broker sent it, on
every clock: the broker's `prompt_timeout`, the shell's own deadline (set in `offer`, while the
prompt was still queued) and the caller's `PROMPT_WAIT`. The shell shows one prompt at a time, so a
prompt behind a slow one was shown with whatever was left, or denied before the user saw it; the
model was told only that the user did not answer in time. A timeout is a denial, so this was safe
but unkind.

**Decision.** (1) *Shown means the broker hears it.* The shell sends `prompt_displayed(prompt)`
(`ipc/prompt_messages.py`, answered `prompt_displayed_ack`, served by the broker only) when the
prompt first becomes the one on screen (`PromptController._next`); `ShowPrompt` gains `queue_ms`.
(2) *Two stages in the broker.* `ShellPrompts.ask` waits up to `PROMPT_QUEUE_WAIT` (125 s) for the
prompt to be displayed, then `prompt_timeout` from the moment the *broker* receives the message:
never a time the shell reports, so a slow or hostile shell gains at most the queue wait. The wait
from the send is therefore at most `prompt_timeout + PROMPT_QUEUE_WAIT` (245 s), the absolute cap,
whatever the shell says or does not say (I9): the second stage is set once, only while the first
runs. `BrokerService._ask` keeps an outer `asyncio.timeout` of that sum as a backstop that no
interface can outlast. (3) *Who may say it.* Only the connection that owns the prompt, once, while it
waits; a forged, duplicate, late or unknown `prompt_displayed` is `Refused(unknown_prompt)` and
changes nothing (it goes through the same per-connection request limits and size caps as an answer).
(4) *The shell's clocks.* A queued prompt has `queue_ms` to come up (past it the shell answers
`deny(prompt_not_shown)`), and its own `expires_in_ms` from first display (past it
`deny(prompt_timeout)`). The chrome shows no countdown (the deadline lives in the viewmodel only), so
the visible time is whatever the controller holds. (5) *Callers.* `PROMPT_WAIT` is now
`MAX_PROMPT_TIMEOUT + PROMPT_QUEUE_WAIT + PROMPT_MARGIN` = 275 s; the client's wait, the daemon's
handler budget, the agent's tool waits (`+10 s`, `+5 s`) and the remembered-cancel window (D35 (5))
follow it, as do `RUN_SETUP_WAIT` and `UNDO_WAIT` (each adds `PROMPT_QUEUE_WAIT` for the "no undo?"
prompt, which goes through the same `_ask`: without it the agent would give up while the broker
still asked, and a late Allow would start an unwaited run, the #60 class), and `BrokerConfig` still requires `prompt_timeout`, the queue wait, three file system
calls and 5 s to fit. (6) *D34's budget must cover it.* A queued prompt can now take up to 245 s
(its tool waits up to 290 s), so the old 300 s budget covered one such prompt and no more: with the
budget spent the reply deadline runs again, D35 takes the prompt down and the fix would largely be cosmetic.
`prompt_wait_seconds` defaults to 600 (two prompts at the longest wait; the ceiling stays 1800).
Queues happen in practice when the tool card's access button (the user's own click) races the
agent's prompt, or when two tasks ask together. User-facing: a reply can now stand still for up to 600 s in all while prompts wait (plus
`reply_timeout_seconds` for everything else), where it was 300 s. (7) *D35 holds.* A late Allow of a
prompt that timed out or was cancelled finds nothing and grants nothing; `cancel_prompts` and a
task ending still take down a prompt that waits unshown (they act on the waiting set, not on the
stages); `cancelled_unshown` is unrelated (a prompt of a run already cancelled). (8) *The model's
text.* A prompt never shown in time is a new `DenialReason`, `prompt_not_shown`: "the user could not
be asked in time: other questions were waiting first"; a prompt shown and not answered stays
`prompt_timeout`. A crossing prompt denied this way is `crossing_denied`. **Tests**:
`tests/broker/test_prompt_full_time.py` (the stages, the cap, who may say it), the daemon-level
cases in `tests/broker/test_shell_prompts.py`, `tests/shell/test_prompt_controller.py` and
`tests/shell/test_broker_prompts.py`. **Consequences.** One more request in the broker's set;
`PromptInterface` gains `queue_wait` and `displayed`; the longest a grant request can take is 275 s
instead of 150 s.
