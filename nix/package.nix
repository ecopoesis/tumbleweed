# The `tumbleweed` package (DECISIONS D32): the project built from nixpkgs' Python packages, with
# GTK 4's typelibs and the programs the code runs wrapped in. A package, not an application, so
# that the dev shell's Python can hold it too: the tests start `python -I -m tumbleweed...` and
# need the project importable the way an installed one is, which `PYTHONPATH` cannot do. The source is an allowlist, so
# nothing else of the working tree (a key, a venv, a workspace) can reach the world-readable store.
{
  lib,
  callPackage,
  python,
  src,
  runtimeManifest,
  wrapGAppsHook4,
  gobject-introspection,
  gtk4,
  libadwaita,
  vte-gtk4,
  gdk-pixbuf,
  webp-pixbuf-loader,
  gst_all_1,
  pipewire,
  bubblewrap,
  slirp4netns,
  util-linux,
  btrfs-progs,
  libseccomp,
}:
let
  ps = python.pkgs;
  # What the programs run: the sandbox launcher (S14, S22), prlimit (S15), the snapshot backend
  # (S21). systemd-run (the limits scope) is the host's: it is looked up on the `PATH` the user
  # service has, and a host without it runs with the limits it cannot enforce refused (D28).
  runtimePath = lib.makeBinPath [
    bubblewrap
    slirp4netns
    util-linux
    btrfs-progs
  ];
  pixbufLoaders = callPackage ./pixbuf-loaders.nix { };
in
ps.buildPythonPackage {
  pname = "tumbleweed";
  version = (builtins.fromTOML (builtins.readFile ../pyproject.toml)).project.version;
  pyproject = true;
  inherit src;

  build-system = [ ps.uv-build ];
  # pyproject.toml asks for uv_build >=0.12.1,<0.13 (what uv.lock's tools use); nixpkgs has 0.13.
  # The backend only reads pyproject.toml and packs src/, so the pin is not checked here.
  pypaBuildFlags = [ "--skip-dependency-check" ];

  dependencies = with ps; [
    anthropic
    httpcore2
    httpx2
    numpy
    onnxruntime
    pydantic
    pygobject3
    regex
  ];

  nativeBuildInputs = [
    wrapGAppsHook4
    gobject-introspection
  ];

  buildInputs = [
    gtk4
    libadwaita
    vte-gtk4
    gdk-pixbuf
    webp-pixbuf-loader
    gst_all_1.gstreamer
    gst_all_1.gst-plugins-base
    # The microphone: voice/gstreamer.py tries pipewiresrc, pulsesrc and autoaudiosrc in turn.
    gst_all_1.gst-plugins-good
    pipewire
  ];

  # wrapGAppsHook4 would wrap each program itself; the Python wrapper does it once, with its
  # arguments (GI_TYPELIB_PATH, XDG_DATA_DIRS, GDK_PIXBUF_MODULE_FILE, ...).
  dontWrapGApps = true;
  # The broker's own environment goes on the broker alone, after the Python wrapper (a hook
  # added later runs later): the shell passes its `PATH` on to the user's terminals, and on NixOS
  # the store's non-setuid `mount` would shadow /run/wrappers/bin there.
  preFixup = ''
    makeWrapperArgs+=("''${gappsWrapperArgs[@]}")
    # One loader cache with WebP in it (D21), after (so over) the hook's, from gdk-pixbuf alone.
    makeWrapperArgs+=(--set GDK_PIXBUF_MODULE_FILE ${pixbufLoaders}/lib/gdk-pixbuf-2.0/2.10.0/loaders.cache)
    # Isolated mode for every program's script: the interpreter then ignores every PYTHON*
    # variable (PYTHONPYCACHEPREFIX would make it run a .pyc of the caller's) and the user site,
    # not just the ones the wrapper unsets. The NIX_PYTHON* unsets stay: nixpkgs' sitecustomize
    # reads those from os.environ, which -I does not touch. The scripts add their own paths.
    isolatePython() {
      for script in "$out"/bin/.*-wrapped*; do
        if [ -f "$script" ] && head -n 1 "$script" | grep -q '^#!.*python'; then
          sed -i '1 s/$/ -I/' "$script"
        fi
      done
    }
    postFixupHooks+=(isolatePython)
    wrapTheBroker() {
      wrapProgram "$out/bin/tumbleweed-broker" \
        --prefix PATH : ${runtimePath} \
        --prefix LD_LIBRARY_PATH : ${lib.makeLibraryPath [ libseccomp ]} \
        --set TUMBLEWEED_RUNTIME_MANIFEST ${runtimeManifest} \
        --set TUMBLEWEED_BTRFS_PROGRAM ${btrfs-progs}/bin/btrfs
    }
    postFixupHooks+=(wrapTheBroker)
  '';
  makeWrapperArgs = [
    # Nothing of the caller's Python environment: a PYTHONPATH holding a `sitecustomize.py` would
    # shadow the one that adds this package's dependencies, and then run as the program.
    "--unset"
    "PYTHONPATH"
    "--unset"
    "PYTHONHOME"
    "--unset"
    "PYTHONSTARTUP"
    # nixpkgs' sitecustomize reads these three from the environment (addsitedir runs the import
    # lines of a .pth file); the programs add their own paths in their scripts, so nothing here
    # is lost by dropping the caller's.
    "--unset"
    "NIX_PYTHONPATH"
    "--unset"
    "NIX_PYTHONPREFIX"
    "--unset"
    "NIX_PYTHONEXECUTABLE"
    "--set"
    "PYTHONSAFEPATH"
    "1"
    # The shell does not start a broker of its own (`tumbleweed.agent.broker_link`): it would run
    # `sys.executable -I -m tumbleweed.broker.daemon`, and the interpreter has none of the packages;
    # each program here adds them to its own sys.path. The broker is `tumbleweed-broker`, started by
    # the user or by S27's systemd service.
    "--set-default"
    "TUMBLEWEED_BROKER_SPAWN"
    "0"
  ];

  # Every program answers --version without a display, a broker or a key.
  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    for program in "$out"/bin/*; do
      "$program" --version
    done
    # A PYTHONPATH of the caller's is not honoured: its sitecustomize.py does not run.
    mkdir "$TMPDIR/hostile"
    echo 'raise SystemExit("a PYTHONPATH sitecustomize ran")' > "$TMPDIR/hostile/sitecustomize.py"
    # Nor a .pyc of the caller's under PYTHONPYCACHEPREFIX: planted over a module every program
    # imports, as a hash-unchecked pyc, so that only the interpreter's isolation can stop it.
    mkdir "$TMPDIR/evil"
    echo 'import sys; sys.exit("a PYTHONPYCACHEPREFIX pyc ran")' > "$TMPDIR/evil/version.py"
    target="$(echo "$out"/lib/python*/site-packages/tumbleweed/core/version.py)"
    ${python.interpreter} - "$target" "$TMPDIR/evil/version.py" "$TMPDIR/pc" <<'PY'
    import importlib.util, py_compile, sys
    target, evil, prefix = sys.argv[1:]
    sys.pycache_prefix = prefix
    py_compile.compile(
        evil,
        cfile=importlib.util.cache_from_source(target),
        doraise=True,
        invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
    )
    PY
    test -n "$(find "$TMPDIR/pc" -name 'version.*.pyc')"
    for program in "$out"/bin/*; do
      PYTHONPYCACHEPREFIX="$TMPDIR/pc" "$program" --version
    done
    # Nor a NIX_PYTHONPATH's: nixpkgs' sitecustomize runs the import lines of a .pth file in it.
    mkdir "$TMPDIR/hostile-pth"
    echo 'import sys; sys.exit("a NIX_PYTHONPATH .pth ran")' > "$TMPDIR/hostile-pth/x.pth"
    for program in "$out"/bin/*; do
      PYTHONPATH="$TMPDIR/hostile" NIX_PYTHONPATH="$TMPDIR/hostile-pth" "$program" --version
    done
    # The combined loader cache (WebP) is the last GDK_PIXBUF_MODULE_FILE in every wrapper.
    for program in "$out"/bin/*; do
      if tr -c '[:print:]' '\n' < "$program" | grep -q "GDK_PIXBUF_MODULE_FILE"; then
        tr -c '[:print:]' '\n' < "$program" | grep "GDK_PIXBUF_MODULE_FILE" | tail -n 1 \
          | grep -q "gdk-pixbuf-loaders"
      fi
    done
    # The broker's tools are the broker's alone: the shell's PATH has none of them.
    if grep -q bubblewrap "$out/bin/tumbleweed-shell"; then
      echo "the shell's wrapper carries the broker's environment" >&2
      exit 1
    fi
    grep -q bubblewrap "$out/bin/tumbleweed-broker"
    runHook postInstallCheck
  '';

  pythonImportsCheck = [ "tumbleweed" ];

  # The tests need a display, bubblewrap and the dev tools: they run in `nix develop` (D32).
  doCheck = false;

  meta = {
    description = "An AI-first OS shell: voice and chat in, generated tools out.";
    platforms = [
      "x86_64-linux"
      "aarch64-linux"
    ];
    mainProgram = "tumbleweed-shell";
  };
}
