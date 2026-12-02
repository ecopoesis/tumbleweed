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

  # The text of the documented default password: a hash, in the store, of a password that the
  # README gives and that is expired at the first boot (D33 (5)). It protects nothing by itself.
  defaultPasswordHash = "$6$tumbleweedsalt$aXAV4Qy6lY/8s9gRd2RO.WFaRmOQMfxwpA29lRvuzSMlb4rDmnVjkPy3XuItt8nbnTq9OgbbzA8Fq97fDScKw1";

  btrfsMount = cfg.btrfs.filesystem;

  # Makes the home a subvolume of the user's, the subvolume snapper keeps history of, the one the
  # broker snapshots into, and the user's directories and config. Idempotent: it runs at every
  # boot and changes nothing that is already right.
  homeSetup = pkgs.writeShellApplication {
    name = "tumbleweed-home-setup";
    runtimeInputs = [
      pkgs.btrfs-progs
      pkgs.coreutils
      pkgs.util-linux
    ];
    text = ''
      user=${lib.escapeShellArg cfg.user}
      home=${lib.escapeShellArg home}
      group="$(id -gn "$user")"
      subvolume_root() { [ "$(stat -f -c %T "$1")" = btrfs ] && [ "$(stat -c %i "$1")" = 256 ]; }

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
        # An earlier run that stopped after the swap below.
        if [ -e "$home.old" ]; then rm -rf "$home.old"; fi
      else
        # A plain directory (the first boot, or an image): copy it into a subvolume, once.
        if [ -e "$home.new" ]; then btrfs subvolume delete "$home.new" || rm -rf "$home.new"; fi
        btrfs subvolume create "$home.new" > /dev/null
        cp -a --reflink=auto "$home/." "$home.new/"
        chown --reference="$home" "$home.new"
        chmod --reference="$home" "$home.new"
        mv "$home" "$home.old"
        mv "$home.new" "$home"
        rm -rf "$home.old"
      fi

      # snapper's own, root's, as snapper requires.
      if [ ! -e "$home/.snapshots" ]; then btrfs subvolume create "$home/.snapshots" > /dev/null; fi
      chmod 0750 "$home/.snapshots"

      data="$home/.local/share/tumbleweed"
      for directory in "$home/.local" "$home/.local/share" "$home/.config"; do
        install -d -m 0755 -o "$user" -g "$group" "$directory"
      done
      install -d -m 0700 -o "$user" -g "$group" "$data" "$home/.config/tumbleweed"
      if [ ! -e ${lib.escapeShellArg snapshotSubvolume} ]; then
        # As the user, so that it is theirs and the file system lets them delete it again.
        runuser -u "$user" -- btrfs subvolume create ${lib.escapeShellArg snapshotSubvolume} > /dev/null
      fi
      chmod 0700 ${lib.escapeShellArg snapshotSubvolume}
      ${lib.optionalString (cfg.settings != { }) ''
        # A copy, never a link, and never over the user's own: the config reader refuses a symlink
        # and a file that is not the user's (agent/config.py).
        if [ ! -e "$home/.config/tumbleweed/config.toml" ]; then
          install -m 0600 -o "$user" -g "$group" ${configFile} "$home/.config/tumbleweed/config.toml"
        fi
      ''}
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
      if [ "$status" -ne 0 ]; then
        ${pkgs.util-linux}/bin/logger -t tumbleweed-kiosk \
          "tumbleweed-shell exited with status $status: starting a terminal"
        exec ${pkgs.foot}/bin/foot -- ${loginShell} -l
      fi
    '';
  };
  # Cage with VT switching (-s), so that VT2's login stays reachable. The login shell gives
  # the session the system's environment (/etc/profile), which a greetd command does not get.
  kioskLauncher = pkgs.writeShellScript "tumbleweed-kiosk" ''
    # Cage needs a renderer; a VM without a GPU has only the software one.
    export WLR_RENDERER_ALLOW_SOFTWARE=1
    exec ${pkgs.cage}/bin/cage -s -- ${kioskSession}/bin/tumbleweed-kiosk-session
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
          voice.stt_url = "http://10.0.2.2:8080/inference";
          voice.tts.piper_path = "/run/current-system/sw/bin/piper";
        }
      '';
      description = ''
        `~/.config/tumbleweed/config.toml`, copied there if the user has none. It never holds the
        API key: the key is read from `~/.config/tumbleweed/api-key` (mode 0600), which nothing
        here writes, so that the key is never in the Nix store.
      '';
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
            assertion = (config.fileSystems ? ${btrfsMount}) && config.fileSystems.${btrfsMount}.fsType == "btrfs";
            message = "services.tumbleweed: fileSystems.\"${btrfsMount}\" must exist with fsType = \"btrfs\" (the home layout, D33 (4))";
          }
          {
            assertion = lib.hasPrefix btrfsMount home;
            message = "services.tumbleweed: the home of ${cfg.user} (${home}) is not on ${btrfsMount}";
          }
        ];

        fileSystems.${btrfsMount}.options = cfg.btrfs.mountOptions;

        users.users.${cfg.user} = {
          isNormalUser = true;
          uid = lib.mkDefault 1000;
          initialHashedPassword = defaultPasswordHash;
        };

        environment.systemPackages = [
          cfg.package
          pkgs.btrfs-progs
          pkgs.snapper
        ];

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
            ExecStart = "${homeSetup}/bin/tumbleweed-home-setup";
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
        # The default password is expired at the first boot, once: the first login with it (VT2,
        # the greeter) has to change it. The kiosk's own login needs no password.
        systemd.services.tumbleweed-password-expiry = {
          description = "Tumbleweed: the default password must be changed at first login";
          wantedBy = [ "multi-user.target" ];
          before = [ "systemd-user-sessions.service" ];
          unitConfig.ConditionPathExists = "!/var/lib/tumbleweed/password-expired";
          path = [ pkgs.shadow ];
          serviceConfig = {
            Type = "oneshot";
            RemainAfterExit = true;
            StateDirectory = "tumbleweed";
          };
          script = ''
            chage -d 0 ${lib.escapeShellArg cfg.user}
            touch /var/lib/tumbleweed/password-expired
          '';
        };

        # greetd's autologin runs the PAM account phase, and an expired password fails it
        # (NEW_AUTHTOK_REQD aborts greetd: it cannot ask for a new one). So greetd's account
        # check ignores expiry, and nothing else: the forced change applies to every other login
        # (VT2's, su, ...). The kiosk's own login has no password; D33 (5) says what this costs.
        # The user's systemd manager (PAM service `systemd-user`) is the same: it cannot start
        # for an expired account, and without it there is no broker.
        security.pam.services.systemd-user.rules.account = {
          unix.control = lib.mkForce "[success=ok new_authtok_reqd=ignore ignore=ignore default=bad]";
          permit = {
            order = 10100;
            control = "required";
            modulePath = "${config.security.pam.package}/lib/security/pam_permit.so";
          };
        };
        security.pam.services.greetd.rules.account = lib.mkForce {
          unix = {
            order = 10000;
            # `ignore`, not `ok`: an `ok` NEW_AUTHTOK_REQD is still the stack's result.
            control = "[success=ok new_authtok_reqd=ignore ignore=ignore default=bad]";
            modulePath = "${config.security.pam.package}/lib/security/pam_unix.so";
          };
          permit = {
            order = 10100;
            control = "required";
            modulePath = "${config.security.pam.package}/lib/security/pam_permit.so";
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
              "--remember-session"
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
