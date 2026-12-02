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
        settings.voice.stt_url = "http://10.0.2.2:8080/inference";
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
          options = config.services.tumbleweed.btrfs.mountOptions;
        };
        # Cage needs a DRM device that is not the default `-vga std` (nixpkgs' own cage test).
        qemu.options = [ "-vga none -device virtio-gpu-pci" ];
      };
    };

  testScript = ''
    import json
    import shlex

    UID = 1000
    ENV = f"XDG_RUNTIME_DIR=/run/user/{UID} HOME=/home/${user} USER=${user} PATH=/run/current-system/sw/bin"


    def as_user(command):
        return machine.succeed(f"runuser -u ${user} -- env {ENV} bash -c {shlex.quote(command)}")


    def as_user_fails(command):
        return machine.fail(f"runuser -u ${user} -- env {ENV} bash -c {shlex.quote(command)}")


    def peer(*arguments):
        out = as_user("${peer} " + " ".join(shlex.quote(a) for a in arguments))
        return json.loads(out.strip().splitlines()[-1])


    start_all()
    machine.wait_for_unit("multi-user.target")

    with subtest("home is btrfs, a subvolume the user owns, mounted for the user to delete subvolumes"):
        machine.wait_for_unit("tumbleweed-home.service")
        machine.succeed("test \"$(stat -f -c %T /home/${user})\" = btrfs")
        machine.succeed("test \"$(stat -c %i /home/${user})\" = 256")  # a subvolume's root
        machine.succeed("test \"$(stat -c %U /home/${user})\" = ${user}")
        print(machine.succeed("findmnt /home; grep home /proc/mounts; grep home /etc/fstab; systemctl cat home.mount"))
        machine.succeed("findmnt -no OPTIONS /home | grep -q user_subvol_rm_allowed")
        # the user, not root, creates and deletes a subvolume in it
        as_user("btrfs subvolume create ~/trial && btrfs subvolume delete ~/trial")
        machine.succeed("test ! -e /home/${user}/trial")
        # the broker's snapshot subvolume is the user's, private
        machine.succeed("test \"$(stat -c '%U %a' /home/${user}/.local/share/tumbleweed/btrfs-snapshots)\" = '${user} 700'")
        machine.succeed("btrfs subvolume show /home/${user}/.local/share/tumbleweed/btrfs-snapshots")

    with subtest("snapper keeps a timeline of the home"):
        machine.succeed("snapper -c home list")
        machine.succeed("systemctl --wait start snapper-timeline.service")
        machine.succeed("snapper -c home list | grep -q single")
        machine.succeed("systemctl is-enabled snapper-timeline.timer")

    with subtest("the kiosk session starts the shell"):
        machine.wait_until_succeeds("pgrep -u ${user} -f bin/cage", timeout=30)
        machine.wait_until_succeeds("pgrep -u ${user} -f tumbleweed-shell", timeout=180)
        machine.sleep(5)
        machine.screenshot("kiosk")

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

    with subtest("a sandboxed run succeeds, with its limits enforced"):
        found = peer("sandbox")
        print(found)
        run = found["run"]
        t.assertEqual(run["exit_code"], 0, run["stderr"])
        t.assertEqual(run["unenforced"], [])
        t.assertEqual(run["landlock"], "applied")
        t.assertIn("Seccomp:\\t2", run["stdout"])
        t.assertIn("NoNewPrivs:\\t1", run["stdout"])
        scope = found["scope"]
        t.assertTrue(scope["unit"], "no systemd scope was seen during the run")
        t.assertIn("user@", scope["properties"]["ControlGroup"])
        t.assertNotEqual(scope["properties"]["MemoryMax"], "infinity")
        t.assertNotEqual(scope["properties"]["TasksMax"], "infinity")
        t.assertEqual(found["prompts"], [])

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
        saved = "/home/${user}/.local/share/tumbleweed/btrfs-snapshots/" + found["snapshot"] + "-0"
        as_user(f"test \"$(stat -c %i {saved})\" = 256")  # a subvolume's root, the user's to see
        t.assertIn("ro=true", machine.succeed(f"btrfs property get -ts {saved}").replace(" ", ""))

    with subtest("the btrfs-marked tests of the repo run here, against a real btrfs"):
        out = machine.succeed(
            "cd ${testsSource} && "
            "files=$(grep -rl --include='*.py' -e 'pytest.mark.btrfs' tests | grep -v '^tests/plugins/') && "
            "test -n \"$files\" && "
            "env PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=${testsSource} "
            "${pytestPython}/bin/python3 -m pytest -m btrfs -rs -p no:cacheprovider "
            "--no-cov --basetemp=/tmp/pt $files 2>&1"
        )
        print(out)
        t.assertRegex(out, r"\b2 passed\b")  # both tests of the file ran
        t.assertNotRegex(out, r"\d+ (skipped|failed|error)")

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

    with subtest("VT2 has a login, and the default password has to be changed"):
        machine.succeed("systemctl is-active getty@tty2.service")
        machine.send_key("alt-f2")
        machine.wait_until_tty_matches("2", "login: ")
        machine.send_chars("${user}\n", delay=0.2)
        machine.wait_until_tty_matches("2", "Password: ")
        machine.send_chars("tumbleweed\n", delay=0.2)
        machine.wait_until_tty_matches("2", "You are required to change your password immediately")
        machine.screenshot("vt2")

    with subtest("no sshd, no listening service"):
        machine.fail("systemctl is-active sshd.service")
        machine.fail("ss -tln | grep -q LISTEN")
  '';
}
