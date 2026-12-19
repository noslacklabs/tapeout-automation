{
  # Open EDA tools for chipflow's LibreLane target, pinned to one nixpkgs snapshot.
  # The input is the immutable release tarball (no GitHub API needed); flake.lock records its hash.
  # These store paths are the ones the counter-ihp reference build ran on (see docs/install.md).
  description = "chipflow open toolchain: OpenROAD/OpenSTA, Yosys, Magic, Netgen, KLayout, Verilator, Icarus, Python 3.14";

  inputs.nixpkgs.url = "https://releases.nixos.org/nixpkgs/nixpkgs-27.05pre1144026.1e69be93f906/nixexprs.tar.zst";

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = nixpkgs.legacyPackages.${system};
      # LibreLane's KLayout and OpenROAD steps run Python from the same interpreter the tools embed;
      # tkinter is imported by a LibreLane dependency.
      python = pkgs.python314.withPackages (ps: [ ps.tkinter ]);
      tools = with pkgs; [ openroad yosys magic-vlsi netgen-vlsi klayout verilator iverilog ruby ];
    in {
      packages.${system} = {
        inherit python;
        default = pkgs.buildEnv {
          name = "chipflow-tools";
          paths = tools ++ [ python pkgs.git pkgs.cacert ];
          pathsToLink = [ "/bin" "/share" "/etc" ];
        };
        # Compiler for the one LibreLane dependency without a Python 3.14 wheel (lln-libparse);
        # used only while pip installs, so the extension links the same libc and libstdc++ as the tools.
        build-tools = pkgs.buildEnv {
          name = "chipflow-build-tools";
          paths = [ pkgs.stdenv.cc pkgs.gnumake pkgs.binutils ];
          pathsToLink = [ "/bin" ];
        };
        # Native libraries that pip-installed wheels in the LibreLane venv load at run time.
        runtime-libs = pkgs.symlinkJoin {
          name = "chipflow-runtime-libs";
          paths = [ (pkgs.lib.getLib pkgs.stdenv.cc.cc) (pkgs.lib.getLib pkgs.expat) (pkgs.lib.getLib pkgs.zlib) ];
        };
      };
      # Store paths of the individual tools, for provenance checks.
      lib.toolPaths = builtins.listToAttrs (map (p: { name = p.pname or p.name; value = "${p}"; }) tools);
      lib.nixpkgsRev = "1e69be93f90631933f1b6cb823bc985c152d2575";
    };
}
