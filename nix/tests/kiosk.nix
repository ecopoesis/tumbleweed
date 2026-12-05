# The NixOS VM test of the kiosk (S27, DECISIONS D33): the PLAN's acceptance list, and the
# mechanism behind each answer (the backend that took the snapshot, the scope that limited the
# run, the manager that started the broker), not only the outcome.
#
# Built with `nix build .#kiosk-vm-test` on a host that has KVM and the `nixos-test` feature.
{
  pkgs,
  self,
  python,
  package,
  testsSource,
}:
let
  # The peer (tests/vm/peer.py) is a test-only client of the broker; it is in this derivation's
  # script and nowhere else (not in the package, the module or the image).
  peerPython = python.withPackages (_: [ package ]);
  peer = "${peerPython}/bin/python3 -I ${testsSource}/tests/vm/peer.py";
  # The repo's `btrfs`-marked tests, run in the VM as root (they make a loopback btrfs).
  pytestPython = python.withPackages (
    ps: with ps; [
      package
      hypothesis
      pytest
      pytest-cov
      pytest-timeout
    ]
  );
  user = "tumbleweed";
  password = "  spaced pw  "; # the test's own, chosen at its first boot: blanks at both ends are kept
in
pkgs.testers.runNixOSTest {
  name = "tumbleweed-kiosk";

  nodes.machine =
    { config, ... }:
    {
      imports = [ self.nixosModules.default ];
      services.tumbleweed = {
        enable = true;
        kiosk.enable = true;
        # The base URL: the shell appends /inference (tests/voice/test_stt_example.py pins it).
        settings.voice.stt_url = "http://10.0.2.2:8080";
      };

      # The home is a btrfs file system of its own, made at the first boot (as snapper's own test).
      virtualisation = {
        memorySize = 3072;
        cores = 2;
        emptyDiskImages = [
          {
            size = 4096;
            driveConfig.deviceExtraOpts.serial = "home";
          }
        ];
        fileSystems."/home" = {
          device = "/dev/disk/by-id/virtio-home";
          fsType = "btrfs";
          autoFormat = true;
          # Mounted before the activation that makes homes, as the image's root is: the home it
          # makes is a plain directory on btrfs, and the conversion to a subvolume runs (D33 (4)).
          neededForBoot = true;
          options = config.services.tumbleweed.btrfs.mountOptions;
        };
        # Cage needs a DRM device that is not the default `-vga std` (nixpkgs' own cage test).
        qemu.options = [ "-vga none -device virtio-gpu-pci" ];
      };
    };

  testScript =
    { nodes, ... }:
    let
      homeSetup = builtins.head (
        pkgs.lib.splitString " " nodes.machine.systemd.services.tumbleweed-home.serviceConfig.ExecStart
      );
    in
    ''
    import json
    import shlex

    UID = 1000
    PASSWORD = "${password}"
    SNAPSHOTS = "/home/${user}/.local/share/tumbleweed/btrfs-snapshots"
    ENV = f"XDG_RUNTIME_DIR=/run/user/{UID} HOME=/home/${user} USER=${user} PATH=/run/current-system/sw/bin"


    def as_user(command):
        return machine.succeed(f"runuser -u ${user} -- env {ENV} bash -c {shlex.quote(command)}")


    def peer(*arguments):
        out = as_user("${peer} " + " ".join(shlex.quote(a) for a in arguments))
        return json.loads(out.strip().splitlines()[-1])


    def kiosk_up():
        machine.wait_until_succeeds("pgrep -u ${user} -f bin/cage", timeout=180)
        machine.wait_until_succeeds("pgrep -u ${user} -f tumbleweed-shell", timeout=180)


    start_all()
    machine.wait_for_unit("multi-user.target")
    machine.wait_for_unit("tumbleweed-home.service")

    with subtest("first boot: the password is chosen on the console before the kiosk starts"):
        machine.wait_until_tty_matches("1", "New password:")
        machine.fail("pgrep -u ${user} -f bin/cage")  # the kiosk waits for it
        machine.fail("test -e /var/lib/tumbleweed/first-boot-done")
        t.assertRegex(machine.succeed("passwd -S ${user}"), r"^${user} L\b")  # locked: not empty (NP), and no password yet
        # Ctrl-D (end of input), Ctrl-C, Ctrl-Z and Ctrl-\ do not end the prompt: it asks again
        pid = machine.succeed("systemctl show -p MainPID --value tumbleweed-first-boot.service").strip()
        for key in ("ctrl-d", "ctrl-c", "ctrl-z", "ctrl-backslash"):
            machine.send_key(key)
            machine.sleep(2)
        # the same process still asks (a restart would be a new one): the traps hold
        t.assertEqual(machine.succeed("systemctl show -p MainPID --value tumbleweed-first-boot.service").strip(), pid)
        machine.succeed("test \"$(systemctl show -p ActiveState --value tumbleweed-first-boot.service)\" = activating")
        machine.succeed("pgrep -f tumbleweed-first-boot")
        machine.send_chars("short\n")
        machine.send_chars("short\n")
        machine.wait_until_tty_matches("1", "Too short")
        machine.send_chars("a-long-enough-one\n")
        machine.send_chars("another-long-one\n")
        machine.wait_until_tty_matches("1", "not the same")

    with subtest("an interrupted prompt (power loss) asks again at the next boot"):
        machine.crash()
        machine.start()
        machine.wait_for_unit("multi-user.target")
        machine.wait_until_tty_matches("1", "New password:")
        machine.fail("test -e /var/lib/tumbleweed/first-boot-done")
        machine.fail("pgrep -u ${user} -f bin/cage")

    with subtest("the chosen password is set, and is nowhere in the store or the units"):
        machine.send_chars(PASSWORD + "\n")
        machine.send_chars(PASSWORD + "\n")
        machine.wait_for_file("/var/lib/tumbleweed/first-boot-done")
        t.assertRegex(machine.succeed("passwd -S ${user}"), r"^${user} P\b")
        machine.fail("grep -rlF -e " + shlex.quote(PASSWORD) + " /etc/systemd /etc/static/systemd /var/lib/tumbleweed")
        machine.fail("systemctl cat tumbleweed-first-boot.service | grep -qF -e " + shlex.quote(PASSWORD))
        machine.fail("journalctl -b --no-pager | grep -qF -e " + shlex.quote(PASSWORD))
        # nor in the system's own tree (what the store holds of /etc and the units)
        machine.fail("grep -RlF -e " + shlex.quote(PASSWORD) + " /run/current-system/etc /run/current-system/systemd")

    with subtest("home is btrfs, a subvolume the user owns, mounted for the user to delete subvolumes"):
        machine.succeed("test \"$(stat -f -c %T /home/${user})\" = btrfs")
        machine.succeed("test \"$(stat -c %i /home/${user})\" = 256")  # a subvolume's root
        machine.succeed("test \"$(stat -c %U /home/${user})\" = ${user}")
        machine.succeed("findmnt -no OPTIONS /home | grep -q user_subvol_rm_allowed")
        # the user, not root, creates and deletes a subvolume in it
        as_user("btrfs subvolume create ~/trial && btrfs subvolume delete ~/trial")
        machine.succeed("test ! -e /home/${user}/trial")
        # the broker's snapshot subvolume is the user's, private
        machine.succeed(f"test \"$(stat -c '%U %a' {SNAPSHOTS})\" = '${user} 700'")
        machine.succeed(f"btrfs subvolume show {SNAPSHOTS}")

    with subtest("snapper keeps a timeline of the home"):
        machine.succeed("snapper -c home list")
        machine.succeed("systemctl --wait start snapper-timeline.service")
        machine.succeed("snapper -c home list | grep -q single")
        machine.succeed("systemctl is-enabled snapper-timeline.timer")

    with subtest("the root service does not follow links the user plants (user to root)"):
        machine.succeed("install -d -m 0755 /srv/victim && install -d -m 0700 /srv/victim2")
        as_user("mv ~/.config ~/.config.moved && ln -s /srv/victim ~/.config")
        as_user("mv ~/.snapshots ~/.snapshots.moved && ln -s /srv/victim2 ~/.snapshots")
        machine.execute("systemctl restart tumbleweed-home.service")
        t.assertEqual(machine.succeed("stat -c '%U %a' /srv/victim").strip(), "root 755")
        t.assertEqual(machine.succeed("stat -c '%U %a' /srv/victim2").strip(), "root 700")
        as_user("rm ~/.config ~/.snapshots && mv ~/.config.moved ~/.config && mv ~/.snapshots.moved ~/.snapshots")
        machine.succeed("systemctl restart tumbleweed-home.service")

    with subtest("an interrupted home conversion is finished or undone, never emptied"):
        # home missing, the new copy whole, the old one still there: finish the swap
        machine.succeed("cd /home && btrfs subvolume create crash.new && echo new > crash.new/f && mkdir crash.old && echo old > crash.old/f && chown ${user} crash.new crash.old")
        machine.succeed("${homeSetup} ${user} /home/crash")
        t.assertEqual(machine.succeed("cat /home/crash/f").strip(), "new")
        machine.succeed("test \"$(stat -c %i /home/crash)\" = 256 && test ! -e /home/crash.old && test ! -e /home/crash.new")
        # home missing, only the old one: put it back (and make it a subvolume)
        machine.succeed("cd /home && mkdir crash2.old && echo old > crash2.old/f && chown ${user} crash2.old")
        machine.succeed("${homeSetup} ${user} /home/crash2")
        t.assertEqual(machine.succeed("cat /home/crash2/f").strip(), "old")
        machine.succeed("test \"$(stat -c %i /home/crash2)\" = 256 && test ! -e /home/crash2.old")
        # nothing at all: a fresh subvolume of the user's
        machine.succeed("${homeSetup} ${user} /home/crash3")
        machine.succeed("test \"$(stat -c '%i %U' /home/crash3)\" = '256 ${user}'")

    with subtest("a hidden entry of the home cannot be granted, even if the user would say yes"):
        paths = [
            ".local/share/systemd/user/tumbleweed-broker.service.d",
            ".local/share/dbus-1/services",
            ".config/systemd/user",
            ".config/sway",
            ".config/foot",
            ".bash_logout",
            ".nix-profile",
            ".local/state/nix",
            ".profile",
            ".some-tool-nobody-lists",
            "dotfiles",  # the ancestor of a hidden link's target: ~/.gitconfig below
        ]
        as_user("mkdir -p " + " ".join("~/" + p for p in paths if p != ".bash_logout" and p != ".profile"))
        as_user("touch ~/.bash_logout ~/.profile")
        as_user("mkdir -p ~/dotfiles && touch ~/dotfiles/x && ln -sfn ~/dotfiles/x ~/.gitconfig")
        control = "Documents/x"  # an ordinary place: the same peer is asked, and the answer is yes
        as_user("mkdir -p ~/" + control)
        found = peer("hidden", *["/home/${user}/" + p for p in [*paths, control]])
        print(found)
        refused, granted = found["results"][:-1], found["results"][-1]
        t.assertEqual([r["granted"] for r in refused], [False] * len(paths))
        for r in refused:
            t.assertIn("protected location", r["message"], r["path"])
        t.assertTrue(granted["granted"], granted)
        t.assertEqual([p["path"] for p in found["prompts"]], ["/home/${user}/" + control])  # only the control was asked

    with subtest("the kiosk session starts the shell"):
        kiosk_up()
        machine.sleep(5)
        machine.screenshot("kiosk")

    with subtest("the second console is reachable from inside the kiosk, and the shell keeps running"):
        machine.send_key("ctrl-alt-f2")
        machine.wait_until_tty_matches("2", "login: ")
        machine.send_key("ctrl-alt-f1")
        machine.sleep(2)
        machine.succeed("pgrep -u ${user} -f tumbleweed-shell")

    with subtest("the broker is the user's service, not the shell's child"):
        as_user("systemctl --user is-active tumbleweed-broker.service")
        broker = as_user("systemctl --user show -p MainPID --value tumbleweed-broker.service").strip()
        manager = machine.succeed("systemctl show -p MainPID --value user@" + str(UID) + ".service").strip()
        t.assertEqual(machine.succeed(f"ps -o ppid= -p {broker}").strip(), manager)
        t.assertEqual(machine.succeed("pgrep -c -u ${user} -f tumbleweed-broker").strip(), "1")
        t.assertEqual(machine.succeed(f"ps -o user= -p {broker}").strip(), "${user}")
        shell = machine.succeed("pgrep -u ${user} -f tumbleweed-shell | head -n 1").strip()
        machine.succeed(f"tr '\\0' '\\n' < /proc/{shell}/environ | grep -qx TUMBLEWEED_BROKER_SPAWN=0")
        # the limits are not switched off, in the unit, the process or the log
        for text in (
            as_user("systemctl --user cat tumbleweed-broker.service"),
            machine.succeed(f"tr '\\0' ' ' < /proc/{broker}/cmdline"),
            machine.succeed("journalctl _UID=" + str(UID) + " --no-pager || true"),
        ):
            for forbidden in ("allow-unenforced-limits", "no-landlock", "DEVELOPMENT SETTING"):
                t.assertNotIn(forbidden, text)
        # the key is not anywhere the broker could read it from
        machine.fail(f"tr '\\0' '\\n' < /proc/{broker}/environ | grep -i 'ANTHROPIC'")
        machine.succeed("test \"$(stat -c %a /home/${user}/.config/tumbleweed/config.toml)\" = 600")
        t.assertIn("stt_url", machine.succeed("cat /home/${user}/.config/tumbleweed/config.toml"))

    with subtest("a terminal of the installed shell finds the system's python3 and PATH (#174)"):
        found = peer("terminal", shell)
        print(found)
        t.assertEqual(found["status"], 0)
        t.assertEqual(found["terminal_python"], "/run/current-system/sw/bin/python3")
        t.assertTrue(found["terminal_path"].startswith("/run/wrappers/bin:"), found["terminal_path"])
        t.assertNotEqual(found["terminal_path"], found["shell_path"])

    with subtest("a sandboxed run succeeds, with its limits enforced by the kernel"):
        found = peer("sandbox")
        print(found)
        run = found["run"]
        t.assertEqual(run["exit_code"], 0, run["stderr"])
        t.assertEqual(run["unenforced"], [])
        t.assertEqual(run["landlock"], "applied")
        t.assertIn("Seccomp:\\t2", run["stdout"])
        t.assertIn("NoNewPrivs:\\t1", run["stdout"])
        # the sandbox's own filter, which the unit's does not include: no Unix socket
        t.assertIn("unix-socket: denied", run["stdout"])
        scope = found["scope"]
        t.assertTrue(scope["unit"], "no systemd scope was seen during the run")
        t.assertIn("user@", scope["properties"]["ControlGroup"])
        for limit in ("MemoryMax", "TasksMax", "CPUQuotaPerSecUSec"):
            t.assertNotEqual(scope["properties"][limit], "infinity", limit)
        t.assertEqual(found["prompts"], [])
        # by behaviour: a run that forks without end is stopped by the scope's TasksMax (EAGAIN)
        fork = found["fork"]
        t.assertEqual(fork["exit_code"], 0, fork["stderr"])
        t.assertRegex(fork["stdout"], r"forked (\d+) error 11")
        forked = int(fork["stdout"].split()[1])
        limit = int(scope["properties"]["TasksMax"])
        # stopped by the scope's own limit: all but the few tasks that are not the program's
        t.assertTrue(limit - 10 <= forked <= limit, (forked, limit))

    with subtest("a write run and its undo go through the prompt and the btrfs backend"):
        as_user("mkdir -p ~/proj/sub ~/other && echo alpha > ~/proj/a.txt && echo beta > ~/proj/sub/b.txt && echo keep > ~/other/a.txt")
        found = peer("write-undo", "/home/${user}/proj", "/home/${user}/other")
        print(found)
        t.assertTrue(found["granted"])
        t.assertFalse(found["refused"])
        t.assertEqual(found["write_run"]["exit_code"], 0, found["write_run"]["stderr"])
        t.assertEqual(found["write_run"]["unenforced"], [])
        t.assertEqual(found["write_run"]["landlock"], "applied")
        # the user was asked, once for each place, and answered each on its own connection
        t.assertEqual([p["path"] for p in found["prompts"]], ["/home/${user}/other", "/home/${user}/proj"])
        t.assertEqual(found["answers"], ["deny", "allow"])
        t.assertEqual(found["listed"], [found["snapshot"]])  # the undo was of the write run
        # the denied place was not written
        t.assertNotEqual(found["denied_write_run"]["exit_code"], 0)
        t.assertEqual(as_user("cat ~/other/a.txt").strip(), "keep")
        # the undo put everything back
        t.assertEqual(as_user("cat ~/proj/a.txt").strip(), "alpha")
        t.assertEqual(as_user("cat ~/proj/sub/b.txt").strip(), "beta")
        as_user("test ! -e ~/proj/new.txt")
        # the mechanism: the audit says btrfs took the snapshot, and it is a read-only subvolume
        audit = [json.loads(line) for line in machine.succeed("cat /home/${user}/.local/share/tumbleweed/broker/audit.jsonl").splitlines()]
        taken = [e for e in audit if e.get("kind") == "snapshot_taken" and e.get("snapshot_kind") == "run"]
        t.assertEqual([e["backends"] for e in taken], [["btrfs"]])
        t.assertEqual([e for e in audit if e.get("kind") in ("snapshot_fallback", "snapshot_refused", "no_undo_accepted")], [])
        saved = SNAPSHOTS + "/" + found["snapshot"] + "-0"
        as_user(f"test \"$(stat -c %i {saved})\" = 256")  # a subvolume's root, the user's to see
        t.assertIn("ro=true", machine.succeed(f"btrfs property get -ts {saved}").replace(" ", ""))

    with subtest("the broker deletes a read-only snapshot it owns (the sweep of an orphan)"):
        orphan = SNAPSHOTS + "/" + peer("snapshot-id")["id"] + "-0"
        as_user(f"btrfs subvolume snapshot -r ~ {orphan}")
        t.assertIn("ro=true", machine.succeed(f"btrfs property get -ts {orphan}").replace(" ", ""))
        # the user cannot delete it themselves: a read-only subvolume is EROFS for its owner
        machine.fail(f"runuser -u ${user} -- btrfs subvolume delete {orphan}")
        as_user("systemctl --user restart tumbleweed-broker.service")  # the sweep at its start
        machine.wait_until_fails(f"test -e {orphan}", timeout=120)
        machine.succeed(f"test -e {saved}")  # the snapshot of the write run has a record: kept
        machine.fail("journalctl _UID=" + str(UID) + " --no-pager | grep -i 'btrfs failed'")

    with subtest("the btrfs-marked tests of the repo run here, against a real btrfs"):
        command = (
            "cd ${testsSource} && "
            "files=$(grep -rl --include='*.py' -e 'pytest.mark.btrfs' tests | grep -v '^tests/plugins/') && "
            "test -n \"$files\" && "
            "env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=${testsSource} TUMBLEWEED_BTRFS_PROGRAM=${pkgs.btrfs-progs}/bin/btrfs "
            "${pytestPython}/bin/python3 -m pytest -m btrfs -p no:cacheprovider --no-cov --basetemp=/tmp/pt "
        )
        collected = int(machine.succeed(command + "--collect-only -q $files | grep -c '::'").strip())
        out = machine.succeed(command + "-rs $files 2>&1")
        print(out)
        t.assertGreater(collected, 0)
        t.assertRegex(out, rf"\b{collected} passed\b")  # every collected test ran, none skipped
        t.assertNotRegex(out, r"\d+ (skipped|failed|error)")

    with subtest("the broker is not the only way in: no listener but the DHCP client"):
        listeners = machine.succeed("ss -tuln --no-header").splitlines()
        t.assertEqual([line for line in listeners if ":68 " not in line], [])
        machine.fail("systemctl is-active sshd.service")

    with subtest("a shell crash yields foot"):
        machine.succeed("pkill -KILL -u ${user} -f tumbleweed-shell")
        machine.wait_until_succeeds("pgrep -u ${user} -x foot", timeout=60)
        machine.succeed("pgrep -u ${user} -f bin/cage")
        machine.screenshot("crash")

    with subtest("the fallback session and the kiosk are offered after the session ends"):
        machine.succeed("pkill -u ${user} -x foot")
        machine.wait_until_succeeds("pgrep -x tuigreet", timeout=60)
        sessions = machine.succeed("tr '\\0' ' ' < /proc/$(pgrep -x tuigreet | head -n 1)/cmdline").split("--sessions ")[1].split()[0]
        machine.succeed(f"grep -q Exec= {sessions}/tumbleweed.desktop")
        machine.succeed(f"grep -q Exec= {sessions}/sway.desktop")
        machine.succeed("test -x /run/current-system/sw/bin/sway")
        machine.screenshot("greeter")

    with subtest("the greeter takes the chosen password (blanks and all); both sessions start from it"):
        started = set()

        def greeter_up():
            machine.wait_until_succeeds("pgrep -x tuigreet", timeout=60)
            machine.wait_until_succeeds("loginctl list-sessions --no-legend | grep -q greeter", timeout=30)
            machine.sleep(2)  # the prompt is drawn on a screen that keeps old text: no text to wait for

        def greeter_login(choose=None):
            greeter_up()
            if choose is not None:
                machine.send_key("f3")  # the session list
                machine.sleep(2)
                machine.send_key(choose)
                machine.send_key("ret")
                machine.sleep(2)
            machine.send_chars("${user}\n", delay=0.2)
            machine.sleep(3)
            machine.send_chars(PASSWORD + "\n", delay=0.2)
            machine.wait_until_succeeds("pgrep -u ${user} -f 'bin/cage|bin/sway'", timeout=90)
            kind = "tumbleweed" if machine.execute("pgrep -u ${user} -f bin/cage")[0] == 0 else "sway"
            machine.wait_until_succeeds(
                "pgrep -u ${user} -f " + ("tumbleweed-shell" if kind == "tumbleweed" else "bin/sway"), timeout=60
            )
            machine.succeed("loginctl list-sessions --no-legend | grep -q ${user}")
            machine.screenshot("greeter-" + kind)
            return kind

        def end_through_logind():
            print(machine.succeed("ps -u ${user} -o pid,stat,args --no-headers"))
            session = machine.succeed("loginctl show-user ${user} -p Display --value").strip()
            t.assertNotEqual(session, "")
            machine.succeed(f"loginctl terminate-session {session}")
            try:
                machine.wait_until_succeeds("pgrep -x tuigreet", timeout=60)
            except Exception:
                print(machine.execute("ps -e -o pid,user,stat,args --no-headers; loginctl list-sessions")[1])
                raise

        started.add(greeter_login())
        end_through_logind()
        for choose in ("down", "up", "down"):
            if len(started) == 2:
                break
            started.add(greeter_login(choose))
            end_through_logind()
        t.assertEqual(started, {"tumbleweed", "sway"})

    with subtest("Enter at the greeter's password starts the kiosk, not the session chosen last"):
        # (the sessions above ended with Sway or the kiosk; the default must be the kiosk)
        t.assertEqual(greeter_login(), "tumbleweed")

    with subtest("a SIGTERM to Cage ends the session: the greeter is back (the second console's pkill cage)"):
        machine.succeed("pkill -TERM cage")
        machine.wait_until_succeeds("pgrep -x tuigreet", timeout=30)
        machine.fail("pgrep -u ${user} -f 'bin/cage|tumbleweed-shell|foot'")
        machine.screenshot("after-cage-term")

    with subtest("a SIGTERM to the launcher alone ends the session too"):
        # This proves the outcome, not the launcher's trap: the launcher leads the console's
        # foreground process group, so its death hangs Cage up whether or not the trap runs.
        t.assertEqual(greeter_login(), "tumbleweed")
        machine.succeed("pkill -TERM -u ${user} -f '^/nix/store/[^ ]*/bin/bash -l /nix/store/[^ ]*-tumbleweed-kiosk$'")
        machine.wait_until_succeeds("pgrep -x tuigreet", timeout=30)
        machine.wait_until_fails("pgrep -u ${user} -f 'tumbleweed-shell|bin/cage|foot'", timeout=20)

    with subtest("a SIGTERM to Cage with a hung (stopped) shell ends the session and leaves no orphan"):
        t.assertEqual(greeter_login(), "tumbleweed")
        machine.succeed("pkill -STOP -u ${user} -f tumbleweed-shell")
        machine.succeed("pkill -TERM cage")
        # the launcher waits three samples, then 5 s of grace for a stopped shell: 60 s is for
        # a slow runner (17 s on a fast one)
        machine.wait_until_succeeds("pgrep -x tuigreet", timeout=60)
        machine.wait_until_fails("pgrep -u ${user} -f 'tumbleweed-shell|bin/cage|foot'", timeout=20)

    with subtest("VT2 has a login that takes the chosen password and refuses another"):
        # The console's old text stays on the screen, so a prompt is waited for with time, not by
        # reading the screen again: type, wait, type.
        def vt2_login(secret):
            machine.sleep(3)
            machine.send_chars("${user}\n", delay=0.2)
            machine.sleep(3)
            machine.send_chars(secret + "\n", delay=0.2)
            machine.sleep(5)

        machine.succeed("systemctl is-active getty@tty2.service")
        machine.send_key("alt-f2")
        machine.wait_until_tty_matches("2", "login: ")
        vt2_login("not the password")
        machine.succeed("journalctl -b -t login --no-pager | grep -q 'FAILED LOGIN.*tty2'")
        machine.fail("test -e /tmp/vt2-login")
        machine.sleep(5)  # login's delay after a failure
        vt2_login(PASSWORD)
        machine.send_chars("id -un > /tmp/vt2-login\n")
        machine.wait_until_succeeds("test \"$(cat /tmp/vt2-login)\" = ${user}")
        machine.screenshot("vt2")

    with subtest("a second boot does not ask for a password again, and the kiosk starts"):
        machine.shutdown()
        machine.start()
        machine.wait_for_unit("multi-user.target")
        kiosk_up()
        t.assertEqual(machine.succeed("systemctl show -p ConditionResult --value tumbleweed-first-boot.service").strip(), "no")
        t.assertRegex(machine.succeed("passwd -S ${user}"), r"^${user} P\b")
        machine.screenshot("second-boot")
  '';
}
