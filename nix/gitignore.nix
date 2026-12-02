# The patterns of .gitignore, the one list of what never reaches the store (DECISIONS D32): the
# whole file, and its "Secrets (never commit)" section. A new secret pattern there is both
# filtered out of the package's source (`secret-names.nix`) and scanned for (`secret-scan.nix`).
{ lib }:
let
  text = builtins.readFile ../.gitignore;
  patternsOf = block: builtins.filter (l: l != "" && !(lib.hasPrefix "#" l)) (lib.splitString "\n" block);
in
{
  all = patternsOf text;
  # From its comment to the next blank line. A .gitignore without it fails evaluation (elemAt
  # past the end), which is the right outcome.
  secrets = patternsOf (
    builtins.head (lib.splitString "\n\n" (builtins.elemAt (lib.splitString "# Secrets (never commit)\n" text) 1))
  );
}
