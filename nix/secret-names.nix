# Whether a file name is one the package's source must never hold: the "Secrets" patterns of
# .gitignore (`gitignore.nix`, the one list) and the byte-code the interpreter writes beside the
# source, matched without regard to case (git here runs with core.ignorecase, and Nix's file
# names are case-sensitive). A glob becomes an anchored regular expression: `*` is any run of
# characters, everything else is itself.
{ lib }:
let
  globToRegex =
    glob:
    lib.concatStringsSep ".*" (map lib.escapeRegex (lib.splitString "*" (lib.toLower glob)));
  secretRegexes = map globToRegex (import ./gitignore.nix { inherit lib; }).secrets;
in
name:
let
  lower = lib.toLower name;
in
builtins.any (regex: builtins.match regex lower != null) secretRegexes
|| builtins.match ".*\\.(pyc|pyo|pyd)" lower != null
|| lower == ".ds_store"
