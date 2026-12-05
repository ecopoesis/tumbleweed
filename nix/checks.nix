# `nix flake check` (DECISIONS D32): what can be proved without a display or a user namespace.
# The test suite itself runs in `nix develop` (CI's `nix` job), which has both.
{
  pkgs,
  runtime,
  src,
  testsSource,
  kioskImage,
  kioskSystem,
  self,
  package,
}:
let
  lib = pkgs.lib;
  # The assertions of the kiosk system with `settings` extended by `extra` (evaluated, not built).
  failedWith =
    extra:
    builtins.filter (assertion: !assertion.assertion) (
      (kioskSystem.extendModules {
        modules = [ { services.tumbleweed.settings = extra; } ];
      }).config.assertions
    );
  scan = import ./secret-scan.nix { inherit pkgs; };
  names = import ./secret-names.nix { inherit (pkgs) lib; };
in
{
  # Builds the package, including its install check: every program answers --version.
  tumbleweed = package;

  # The flake source (what `nix` copied to the store, world-readable) holds no secret-named file.
  # With a git checkout that is the tracked files; a `path:` flake would hold the whole directory.
  flake-source-has-no-secrets = pkgs.runCommand "flake-source-has-no-secrets" { } ''
    ${scan} ${self} secrets
    touch $out
  '';

  # The package's source is the allowlist and nothing in it is ignored by git.
  package-source-is-clean = pkgs.runCommand "package-source-is-clean" { } ''
    ${scan} ${src} all
    expected="README.md
    pyproject.toml
    src"
    [ "$(ls -A ${src})" = "$expected" ] || { echo "unexpected top-level entries:"; ls -A ${src}; exit 1; }
    touch $out
  '';

  # What the VM test copies to the store (pyproject.toml and tests/) holds nothing the scan names.
  tests-source-is-clean = pkgs.runCommand "tests-source-is-clean" { } ''
    ${scan} ${testsSource} all
    touch $out
  '';

  # What the VM test cannot see, because the test node replaces `fileSystems` (qemu-vm): the
  # image's root has the option that lets the broker delete its snapshots, and grows with the disk.
  kiosk-image-root =
    assert builtins.elem "user_subvol_rm_allowed" kioskImage.fileSystems."/".options;
    assert kioskImage.fileSystems."/".autoResize;
    assert kioskImage.boot.growPartition;
    assert kioskImage.fileSystems."/".fsType == "btrfs";
    assert kioskImage.users.users.tumbleweed.extraGroups == [ ]; # no administrator
    assert builtins.all (
      account:
      builtins.all (option: kioskImage.users.users.${account}.${option} == null) [
        "initialPassword"
        "initialHashedPassword"
        "hashedPasswordFile"
        "hashedPassword"
        "password"
      ]
    ) [ "root" "tumbleweed" ];
    pkgs.runCommand "kiosk-image-root" { } "touch $out";

  # The scan itself works: it must fail on a tree with a key and a PEM file in it. Without this a
  # scan that matched nothing would pass forever.
  secret-scan-detects-a-key =
    pkgs.runCommand "secret-scan-detects-a-key"
      { }
      ''
        mkdir -p fixture/src
        touch fixture/.env.local fixture/src/SERVER.PEM fixture/src/ok.py
        if ${scan} fixture secrets 2> out; then
          echo "the scan passed a tree with a key in it" >&2
          exit 1
        fi
        grep -q '\.env\.local' out
        grep -qi server.pem out
        touch $out
      '';

  # The source filter and the scan read the same .gitignore: the names it drops are the ones the
  # scan looks for. Evaluated, not built: the assertion fails the evaluation of the check.
  secret-names-follow-gitignore =
    assert builtins.all names [
      ".anthropic-key"
      ".ANTHROPIC-KEY"
      "server.key"
      "SERVER.PEM"
      ".env"
      ".env.local"
      "x.pyc"
    ];
    assert !(builtins.any names [
      "main.py"
      "key.py"
      "environment.py"
      "README.md"
    ]);
    pkgs.runCommand "secret-names-follow-gitignore" { } "touch $out";

  # `secretNamed` looks inside lists: a list of tables holding a secret-named key fails the
  # evaluation of the module (S27 review, #181), and the same list with an innocent key does not.
  # Evaluated, not built: the assertions fail the evaluation of the check.
  settings-lists-are-searched-for-secrets =
    assert builtins.any (assertion: lib.hasInfix "api_token" assertion.message) (failedWith {
      extra.entries = [ { api_token = "x"; } ];
    });
    assert builtins.any (assertion: lib.hasInfix "password" assertion.message) (failedWith {
      extra.entries = [ { inner = [ { password = "x"; } ]; } ];
    });
    assert failedWith { extra.entries = [ { colour = "green"; } ]; } == [ ];
    pkgs.runCommand "settings-lists-are-searched-for-secrets" { } "touch $out";

  # The sandbox runtime: Python with Pillow and numpy starts as the sandbox starts it (`-I`:
  # no environment, no current directory), and its closure is only that.
  sandbox-runtime =
    pkgs.runCommand "sandbox-runtime"
      {
        nativeBuildInputs = [ pkgs.jq ];
      }
      ''
        ${runtime.env}/bin/python3 -I -c '
        import PIL.Image, numpy
        image = PIL.Image.new("RGB", (4, 4), (10, 20, 30))
        assert numpy.asarray(image).shape == (4, 4, 3)
        '
        jq -e --arg env ${runtime.env} '
          .kind == "tumbleweed.nix-runtime/1"
          and all(.mounts[]; startswith("/nix/store/"))
          and (.mounts | index($env) != null)
          and (.interpreter == $env + "/bin/python3")
          and (.path == $env + "/bin")' ${runtime.manifest} > /dev/null
        # The closure carries nothing of the UI, the project or its tests.
        if jq -r '.mounts[]' ${runtime.manifest} | grep -Ei 'gtk|tumbleweed|pytest|adwaita|gstreamer'; then
          echo "the runtime closure holds more than the sandbox needs" >&2
          exit 1
        fi
        touch $out
      '';
}
