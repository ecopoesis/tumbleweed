# `services.tumbleweed` (DECISIONS D33): the broker as the user's systemd service, the home as a
# btrfs subvolume the user owns, and (with `kiosk.enable`) a machine that boots straight into the
# shell with escape hatches that survive a crash of it.
#
# Nothing here weakens a sandbox: there is no option for a broker that grants without the user's
# prompt, runs without Landlock or runs without enforced limits, and the VM test asserts that the
# running broker has none of those flags (nix/tests/kiosk.nix).
{ self }:
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.services.tumbleweed;
  settingsFormat = pkgs.formats.toml { };
  configFile = settingsFormat.generate "tumbleweed-config.toml" cfg.settings;

  account = config.users.users.${cfg.user};
  home = account.home;
  # The broker's read-only subvolume snapshots go here: a subvolume of the user's own, inside the
  # home subvolume (a snapshot of the home leaves a nested subvolume out, so it does not hold
  # itself), on the deny list through `--btrfs-snapshots`.
  snapshotSubvolume = "${home}/.local/share/tumbleweed/btrfs-snapshots";

  btrfsMount = cfg.btrfs.filesystem;

  # The attribute names in `settings`, at any depth, that look like a secret (`key_file` is the
  # one setting that names a key and holds only a path, checked apart).
  secretNamed =
    value:
    if lib.isAttrs value then
      lib.concatMap (
        name:
        lib.optional (
          name != "key_file" && builtins.match ".*(key|token|secret|password).*" (lib.toLower name) != null
        ) name
        ++ secretNamed value.${name}
      ) (lib.attrNames value)
    else if lib.isList value then
      lib.concatMap secretNamed value
    else
      [ ];

  # Makes the home a subvolume of the user's, the subvolume snapper keeps history of, the one the
  # broker snapshots into, and the user's directories and config. Idempotent: it runs at every
  # boot and changes nothing that is already right. `tumbleweed-home-setup USER HOME`.
  #
  # It runs as root on a home the user owns, so it touches that tree only **as the user**
  # (`runuser`): a link the user planted (`~/.config` -> /etc) is then only as powerful as the
  # user. What root does itself is the home subvolume (a sibling in /home, root's directory) and
  # snapper's `.snapshots`, which it creates only if nothing is there, and never chmods or
  # follows (S27 review, D33 (4)).
  homeSetup = pkgs.writeShellApplication {
    name = "tumbleweed-home-setup";
    runtimeInputs = [
      pkgs.btrfs-progs
      pkgs.coreutils
      pkgs.util-linux
    ];
    text = ''
      user="$1"
      home="$2"
      group="$(id -gn "$user")"
      as_user() { runuser -u "$user" -- "$@"; }
      subvolume_root() { [ "$(stat -f -c %T "$1")" = btrfs ] && [ "$(stat -c %i "$1")" = 256 ]; }

      # An interrupted conversion (below) is finished or undone first, before anything else could
      # make an empty home that the next step would then delete the old one for. The new copy is
      # whole whenever the home itself is missing: it is renamed only after the copy ended.
      if [ ! -e "$home" ]; then
        if [ -e "$home.new" ] && [ -e "$home.old" ]; then
          mv "$home.new" "$home"
        elif [ -e "$home.old" ]; then
          mv "$home.old" "$home"
        fi
      fi
      if [ ! -e "$home" ]; then
        # /home is a file system of its own, mounted after the activation that makes homes: the
        # home it made is under the mount.
        btrfs subvolume create "$home" > /dev/null
        chown "$user:$group" "$home"
        chmod 0700 "$home"
      fi
      if [ "$(stat -f -c %T "$home")" != btrfs ]; then
        echo "$home is not on btrfs" >&2
        exit 1
      fi
      if subvolume_root "$home"; then
        # Only now is the old copy not needed (it is there after a run that stopped after the swap).
        if [ ! -e "$home.new" ] && [ -e "$home.old" ]; then rm -rf "$home.old"; fi
      else
        # A plain directory (the first boot of an image): copy it into a subvolume, once.
        if [ -e "$home.new" ]; then btrfs subvolume delete "$home.new" || rm -rf "$home.new"; fi
        btrfs subvolume create "$home.new" > /dev/null
        cp -a --reflink=auto "$home/." "$home.new/"
        chown --reference="$home" "$home.new"
        chmod --reference="$home" "$home.new"
        mv "$home" "$home.old"
        mv "$home.new" "$home"
        rm -rf "$home.old"
      fi

      # snapper's own, root's, as snapper requires: created if there is nothing, never chmodded
      # (the user owns the directory it is in and can rename it; snapper itself refuses one that
      # is not a root-owned subvolume).
      if [ -L "$home/.snapshots" ]; then
        echo "$home/.snapshots is a link: left alone" >&2
      elif [ ! -e "$home/.snapshots" ]; then
        btrfs subvolume create "$home/.snapshots" > /dev/null
      fi

      data="$home/.local/share/tumbleweed"
      snapshots="$data/btrfs-snapshots"
      as_user install -d -m 0755 "$home/.local" "$home/.local/share" "$home/.config"
      as_user install -d -m 0700 "$data" "$home/.config/tumbleweed"
      if [ ! -e "$snapshots" ]; then
        # The user's own subvolume, so that the file system lets them delete it and what is in it.
        as_user btrfs subvolume create "$snapshots" > /dev/null
      fi
      as_user chmod 0700 "$snapshots"
      ${lib.optionalString (cfg.settings != { }) ''
        # A copy, never a link, and never over the user's own: the config reader refuses a symlink
        # and a file that is not the user's (agent/config.py).
        if [ ! -e "$home/.config/tumbleweed/config.toml" ]; then
          as_user install -m 0600 ${configFile} "$home/.config/tumbleweed/config.toml"
        fi
      ''}
    '';
  };

  # The first boot: the password is chosen on the console, before greetd (and so before the
  # kiosk) starts (D33 (5)). Nothing of it is in the store, a unit or an argument list: it is read
  # from the terminal into the shell's memory and written through a pipe to chpasswd. The marker
  # is written only after chpasswd succeeded, so an interrupted prompt (power loss) asks again.
  firstBoot = pkgs.writeShellApplication {
    name = "tumbleweed-first-boot";
    runtimeInputs = [
      pkgs.coreutils
      pkgs.shadow
    ];
    text = ''
      user=${lib.escapeShellArg cfg.user}
      minimum=8
      echo
      echo "Tumbleweed: first boot."
      echo "Choose a password for $user (at least $minimum characters). It is asked for at the"
      echo "greeter and on the second console (Ctrl+Alt+F2); the kiosk itself starts without it."
      # Ctrl-C, Ctrl-Z and Ctrl-\ do not end the prompt: it is how the kiosk is let in.
      trap "" INT TSTP QUIT
      echo
      while :; do
        # `IFS=` keeps blanks in the password; a Ctrl-D (end of input) asks again.
        IFS= read -r -s -p "New password: " first || { echo; continue; }
        echo
        IFS= read -r -s -p "Again: " second || { echo; continue; }
        echo
        if [ "''${#first}" -lt "$minimum" ]; then
          echo "Too short: at least $minimum characters."
        elif [ "$first" != "$second" ]; then
          echo "The two are not the same."
        elif printf '%s:%s\n' "$user" "$first" | chpasswd; then
          break
        else
          echo "The password could not be set. Try again."
        fi
      done
      touch /var/lib/tumbleweed/first-boot-done
      echo "Password set. Starting Tumbleweed."
    '';
  };

  # What `tumbleweed-shell` runs under Cage: the broker's service first (the shell reconnects
  # with backoff all the same), then the shell, and a terminal if the shell does not exit cleanly.
  # Absolute paths and no `runtimeInputs`: the shell's environment is the session's, and passes
  # its PATH on to the terminals (#174).
  loginShell = "${pkgs.bashInteractive}/bin/bash";
  kioskSession = pkgs.writeShellApplication {
    name = "tumbleweed-kiosk-session";
    text = ''
      ${config.systemd.package}/bin/systemctl --user start tumbleweed-broker.service \
        || echo "the broker service did not start" >&2
      if ${cfg.package}/bin/tumbleweed-shell; then
        status=0
      else
        status=$?
      fi
      # 143 and 129 are the end of the session asked for (the launcher's TERM or HUP): no terminal
      # against a compositor that is going away.
      if [ "$status" -ne 0 ] && [ "$status" -ne 143 ] && [ "$status" -ne 129 ]; then
        ${pkgs.util-linux}/bin/logger -t tumbleweed-kiosk \
          "tumbleweed-shell exited with status $status: starting a terminal"
        exec ${pkgs.foot}/bin/foot -- ${loginShell} -l
      fi
    '';
  };
  # Cage with VT switching (-s), so that VT2's login stays reachable. The login shell gives
  # the session the system's environment (/etc/profile), which a greetd command does not get.
  # Cage is not exec'd: asked to stop (SIGTERM, `pkill cage` from the second console), Cage waits
  # for its child, which waits for the compositor, and nothing ends. So the launcher ends the
  # session's processes first (parents before children, so that the session script does not start
  # a terminal), then Cage. It does the same if it is told to (TERM, HUP), and when it sees Cage
  # waiting for its child (`do_wait`, three samples in a row), which Cage does only once it has
  # been asked to stop.
  kioskLauncher = pkgs.writeShellScript "tumbleweed-kiosk" ''
    # Cage needs a renderer; a VM without a GPU has only the software one.
    export WLR_RENDERER_ALLOW_SOFTWARE=1
    ${pkgs.cage}/bin/cage -s -- ${kioskSession}/bin/tumbleweed-kiosk-session &
    cage=$!
    descendants() {
      local child
      for child in $(${pkgs.procps}/bin/pgrep -P "$1"); do
        echo "$child"
        descendants "$child"
      done
    }
    # What a process started at (field 22 of /proc/PID/stat, after the command name): a pid is the
    # same process only if this is too, so a pid reused after Cage crashed is never signalled.
    started() { ${pkgs.gnused}/bin/sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | ${pkgs.coreutils}/bin/cut -d' ' -f20; }
    # "pid:start" of each descendant of Cage now.
    listing() {
      local child
      for child in $(descendants "$cage"); do
        echo "$child:$(started "$child")"
      done
    }
    # Signal the listed processes that are still the same ones.
    signal_listed() {
      local each
      for each in $2; do
        if [ "$(started "''${each%%:*}")" = "''${each#*:}" ]; then
          kill "-$1" "''${each%%:*}" 2>/dev/null || true
        fi
      done
    }
    alive_listed() {
      local each
      for each in $1; do
        if [ "$(started "''${each%%:*}")" = "''${each#*:}" ]; then echo "$each"; fi
      done
    }
    # TERM, a grace period, then KILL for what is left (a stopped shell ignores TERM).
    end_listed() {
      signal_listed TERM "$1"
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        [ -z "$(alive_listed "$1")" ] && break
        sleep 0.5
      done
      signal_listed KILL "$1"
    }
    end_session() {
      trap "" TERM HUP
      listed="$(listing)"
      # parents first (the order of `descendants`): the session script must not start a terminal
      signal_listed TERM "$listed"
      kill -TERM "$cage" 2>/dev/null || true
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        kill -0 "$cage" 2>/dev/null || break
        sleep 0.5
      done
      kill -KILL "$cage" 2>/dev/null || true
      for _ in 1 2 3 4 5 6 7 8 9 10; do
        [ -z "$(alive_listed "$listed")" ] && break
        sleep 0.5
      done
      signal_listed KILL "$listed"
      exit 0
    }
    trap end_session TERM HUP
    # The `pkill cage` path below reads /proc/PID/wchan, which is a symbol name only on a kernel
    # with kallsyms: look at a sleeping process once, and say so if the path is lost.
    ${pkgs.coreutils}/bin/sleep 3 &
    probe=$!
    ${pkgs.coreutils}/bin/sleep 0.3
    case "$(${pkgs.coreutils}/bin/cat "/proc/$probe/wchan" 2>/dev/null)" in
      "" | 0 | "?")
        ${pkgs.util-linux}/bin/logger -t tumbleweed-kiosk -p user.warning \
          "this kernel gives no wchan: 'pkill cage' will not end a hung session; use 'loginctl terminate-user ${cfg.user}'"
        ;;
    esac
    kill "$probe" 2>/dev/null || true
    known=""
    waiting=0
    while kill -0 "$cage" 2>/dev/null; do
      known="$(listing)"
      # Cage in `do_wait` on three samples in a row (about three seconds) has been asked to stop
      # and waits for its child for good; a single sample may be Cage reaping a helper (Xwayland)
      # while it runs well, and must not end a healthy session.
      if [ "$(${pkgs.coreutils}/bin/cat "/proc/$cage/wchan" 2>/dev/null)" = do_wait ]; then
        waiting=$((waiting + 1))
      else
        waiting=0
      fi
      if [ "$waiting" -ge 3 ]; then
        end_session
      fi
      sleep 1 &
      wait $! || true
    done
    # Cage is gone (a crash): what it started is not left behind in the session. A TERM now must
    # not cut this short (end_session would list nothing: Cage's children are orphans by now).
    trap "" TERM HUP
    end_listed "$known"
    wait "$cage" || true
  '';
  sessionDesktop =
    pkgs.runCommand "tumbleweed-session"
      {
        passthru.providedSessions = [ "tumbleweed" ];
      }
      ''
        mkdir -p $out/share/wayland-sessions
        cat > $out/share/wayland-sessions/tumbleweed.desktop <<EOF
        [Desktop Entry]
        Name=Tumbleweed
        Comment=The Tumbleweed shell in a kiosk
        Exec=${loginShell} -l ${kioskLauncher}
        Type=Application
        DesktopNames=Tumbleweed
        EOF
      '';
in
{
  options.services.tumbleweed = {
    enable = lib.mkEnableOption "Tumbleweed: the broker as a user service, and its home layout";

    user = lib.mkOption {
      type = lib.types.str;
      default = "tumbleweed";
      description = "The one user the broker runs for and the kiosk logs in.";
    };

    package = lib.mkOption {
      type = lib.types.package;
      default = self.packages.${pkgs.stdenv.hostPlatform.system}.tumbleweed;
      defaultText = lib.literalExpression "the flake's tumbleweed package";
      description = ''
        The Tumbleweed package. Its wrapper holds the sandbox runtime closure's manifest.
      '';
    };

    settings = lib.mkOption {
      type = settingsFormat.type;
      default = { };
      example = lib.literalExpression ''
        {
          # The base URL of whisper-server: the shell appends /inference itself.
          voice.stt_url = "http://10.0.2.2:8080";
        }
      '';
      description = ''
        `~/.config/tumbleweed/config.toml`, copied there if the user has none. It never holds the
        API key: the key is read from `~/.config/tumbleweed/api-key` (mode 0600), which nothing
        here writes, so that the key is never in the Nix store (an attribute named like a key,
        token, secret or password is refused: the store is world-readable). The image has none
        unless this is set; the file is the user's afterwards.
      '';
    };

    piper = {
      enable = lib.mkEnableOption ''
        Piper (speech output) in the system and its `piper_path` in the config. Off in the image:
        Piper pulls in PyTorch, which is most of a 13 GB download (#178). The voice model is a
        file of the user's: `voice.tts.voice_model`.
      ''
;
    };

    btrfs = {
      mountOptions = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ "user_subvol_rm_allowed" ];
        readOnly = true;
        description = ''
          The mount options the module adds to that file system. The NixOS test VM replaces
          `fileSystems` wholesale (`virtualisation.fileSystems`), so its node repeats these.
        '';
      };
      filesystem = lib.mkOption {
        type = lib.types.str;
        default = "/home";
        description = ''
          The mount point of the btrfs file system that holds the user's home. It must be one of
          `fileSystems`, with `fsType = "btrfs"`; the module adds `user_subvol_rm_allowed` to it,
          so that the broker, which is the user, can delete the snapshot subvolumes it made.
        '';
      };
    };

    kiosk = {
      enable = lib.mkEnableOption ''
        the kiosk: greetd logs the user straight into the Tumbleweed session (Cage), offers the
        Tumbleweed and Sway sessions after it, and a getty on VT2; PipeWire for audio'';
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        assertions = [
          {
            assertion = config.users.mutableUsers;
            message = "services.tumbleweed: users.mutableUsers must be true: the password chosen at the first boot lives in /etc/shadow, which every activation would rewrite without it";
          }
          {
            assertion = (config.fileSystems ? ${btrfsMount}) && config.fileSystems.${btrfsMount}.fsType == "btrfs";
            message = "services.tumbleweed: fileSystems.\"${btrfsMount}\" must exist with fsType = \"btrfs\" (the home layout, D33 (4))";
          }
          {
            assertion = lib.hasPrefix "${lib.removeSuffix "/" btrfsMount}/" home;
            message = "services.tumbleweed: the home of ${cfg.user} (${home}) is not on ${btrfsMount}";
          }
          {
            assertion = secretNamed cfg.settings == [ ];
            message = "services.tumbleweed.settings: ${lib.concatStringsSep ", " (secretNamed cfg.settings)} look like secrets, and the Nix store is world-readable: put the API key in ~/.config/tumbleweed/api-key (mode 0600)";
          }
          {
            assertion = !(lib.any (prefix: lib.hasPrefix prefix (cfg.settings.agent.key_file or "")) [
              "/nix/"
              "/run/current-system"
              "/run/booted-system"
            ]);
            message = "services.tumbleweed.settings.agent.key_file is in the Nix store (or a link into it), which is world-readable";
          }
        ];

        services.tumbleweed.settings = lib.mkIf cfg.piper.enable {
          voice.tts.piper_path = "/run/current-system/sw/bin/piper";
        };

        fileSystems.${btrfsMount}.options = cfg.btrfs.mountOptions;

        users.users.${cfg.user} = {
          isNormalUser = true;
          uid = lib.mkDefault 1000;
        };

        environment.systemPackages = [
          cfg.package
          pkgs.btrfs-progs
          pkgs.snapper
        ]
        ++ lib.optional cfg.piper.enable pkgs.piper-tts;

        # The broker: the user's own service, not the system's and not the shell's child (#156).
        systemd.user.services.tumbleweed-broker = {
          description = "Tumbleweed broker (grants, tasks, sandboxes)";
          wantedBy = [ "default.target" ];
          unitConfig.ConditionUser = cfg.user;
          # `systemd-run` (the limits scope); the package's wrapper adds bubblewrap, slirp4netns,
          # prlimit and btrfs.
          path = [ config.systemd.package ];
          serviceConfig = {
            ExecStart = "${cfg.package}/bin/tumbleweed-broker --btrfs-snapshots %h/.local/share/tumbleweed/btrfs-snapshots";
            Restart = "on-failure";
            RestartSec = 2;
            # What a process that makes namespaces can take (D33 (2)); not the file-system and
            # namespace restrictions, which would put the broker in a namespace of its own or stop
            # bubblewrap, and not MemoryDenyWriteExecute (ctypes).
            NoNewPrivileges = true;
            UMask = "0077";
            LockPersonality = true;
            RestrictSUIDSGID = true;
            RestrictRealtime = true;
          };
        };

        systemd.services.tumbleweed-home = {
          description = "Tumbleweed: the home as a btrfs subvolume the user owns";
          wantedBy = [ "multi-user.target" ];
          before = [
            "systemd-user-sessions.service"
            "snapper-timeline.service"
            "snapper-cleanup.service"
          ];
          unitConfig.RequiresMountsFor = [ home ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            ExecStart = "${homeSetup}/bin/tumbleweed-home-setup ${cfg.user} ${home}";
          };
        };

        services.snapper.configs.home = {
          SUBVOLUME = home;
          ALLOW_USERS = [ cfg.user ];
          TIMELINE_CREATE = true;
          TIMELINE_CLEANUP = true;
        };
      }

      (lib.mkIf cfg.kiosk.enable {
        # The password is chosen on the console at the first boot, before greetd starts (D33 (5)).
        # `requiredBy`: if the prompt fails, the kiosk does not start without a password having
        # been set. Interrupted, it simply asks again at the next boot.
        systemd.services.tumbleweed-first-boot = {
          description = "Tumbleweed: choose the password at the first boot";
          requiredBy = [ "greetd.service" ];
          before = [ "greetd.service" ];
          unitConfig.ConditionPathExists = "!/var/lib/tumbleweed/first-boot-done";
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            StateDirectory = "tumbleweed";
            ExecStart = "${firstBoot}/bin/tumbleweed-first-boot";
            StandardInput = "tty-force";
            StandardOutput = "tty";
            StandardError = "tty";
            TTYPath = "/dev/tty1";
            TTYReset = true;
            TTYVHangup = true;
            TTYVTDisallocate = true;
            TimeoutStartSec = "infinity";
            # Whatever ends the prompt without a password set, it asks again (the kiosk waits).
            Restart = "on-failure";
            # Restarts go straight to the next attempt: the unit never shows as failed, so greetd
            # (which it is required by) is not failed with it.
            RestartMode = "direct";
            RestartSec = 1;
          };
        };

        services.greetd = {
          enable = true;
          useTextGreeter = true;
          settings = {
            # Straight into the kiosk; when it ends, the greeter below.
            initial_session = {
              command = "${loginShell} -l ${kioskLauncher}";
              user = cfg.user;
            };
            default_session.command = lib.concatStringsSep " " [
              "${pkgs.tuigreet}/bin/tuigreet"
              "--time"
              "--sessions ${config.services.displayManager.sessionData.desktops}/share/wayland-sessions"
              # Enter at the password starts the kiosk again (not whatever was chosen last).
              "--cmd '${loginShell} -l ${kioskLauncher}'"
            ];
          };
        };
        services.displayManager.sessionPackages = [ sessionDesktop ];

        # The fallback session: a plain Sway, with `foot` as its terminal.
        programs.sway = {
          enable = true;
          extraPackages = [ pkgs.foot ];
        };

        # The escape hatch below the compositor: a login on VT2 (the others on demand).
        systemd.services."getty@tty2".wantedBy = [ "getty.target" ];

        hardware.graphics.enable = true;
        fonts.packages = [ pkgs.dejavu_fonts ];
        security.rtkit.enable = true;
        services.pipewire = {
          enable = true;
          alsa.enable = true;
          pulse.enable = true;
        };

        environment.systemPackages = [
          pkgs.foot
          pkgs.adwaita-icon-theme
          pkgs.python3
        ];
      })
    ]
  );
}
