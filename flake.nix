{
  description = "isatomic build and cloud CPU matrix environment";

  inputs = {
    nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";
  };

  outputs = {
    self,
    nixpkgs,
  }: let
    supportedSystems = ["x86_64-linux"];
    forAllSystems = nixpkgs.lib.genAttrs supportedSystems;
  in {
    packages = forAllSystems (system: let
      pkgs = nixpkgs.legacyPackages.${system};
      mkIsatomic = stdenv: static:
        stdenv.mkDerivation {
          pname = "isatomic";
          version = "2.0.0";
          src = ./.;

          nativeBuildInputs = [pkgs.cmake];

          cmakeFlags =
            [
              "-DCMAKE_BUILD_TYPE=Release"
              "-DISATOMIC_WARNINGS_AS_ERRORS=ON"
            ]
            ++ pkgs.lib.optional static "-DISATOMIC_STATIC=ON";
        };
      isatomic = mkIsatomic pkgs.stdenv false;
      static = mkIsatomic pkgs.pkgsStatic.stdenv true;
    in {
      inherit isatomic static;
      default = isatomic;
    });

    apps = forAllSystems (system: {
      isatomic = {
        type = "app";
        program = "${self.packages.${system}.isatomic}/bin/isatomic";
      };
      default = self.apps.${system}.isatomic;
    });

    devShells = forAllSystems (system: let
      pkgs = nixpkgs.legacyPackages.${system};
    in {
      default = pkgs.mkShell {
        packages = [
          pkgs.cmake
          pkgs.ninja
          pkgs.python3
          pkgs.openssh
          pkgs.awscli2
          pkgs.google-cloud-sdk
          pkgs.pre-commit
        ];
      };
    });
  };
}
