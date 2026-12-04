{
  description = "Sync Moodle course files to a local folder";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixpkgs-unstable";

  outputs =
    { self, nixpkgs }:
    let
      forAllSystems = nixpkgs.lib.genAttrs [ "aarch64-darwin" ];
    in
    {
      packages = forAllSystems (
        system:
        let
          pkgs = nixpkgs.legacyPackages.${system};
        in
        {
          default = pkgs.stdenvNoCC.mkDerivation {
            pname = "moodle-sync";
            version = "0-unstable";

            src = pkgs.lib.fileset.toSource {
              root = ./.;
              fileset = ./moodle_sync.py;
            };

            nativeBuildInputs = [ pkgs.makeWrapper ];

            installPhase = ''
              runHook preInstall
              mkdir -p $out/share/moodle-sync $out/bin
              cp moodle_sync.py $out/share/moodle-sync/
              makeWrapper ${pkgs.python3.interpreter} $out/bin/moodle-sync \
                --add-flags $out/share/moodle-sync/moodle_sync.py \
                --prefix PATH : ${
                  pkgs.lib.makeBinPath [
                    pkgs.git
                    pkgs.python3
                  ]
                }
              runHook postInstall
            '';

            meta.mainProgram = "moodle-sync";
          };
        }
      );

      homeModules.default =
        {
          config,
          lib,
          pkgs,
          ...
        }:
        let
          cfg = config.services.moodle-sync;
          exe = lib.getExe cfg.package;
          toml = pkgs.formats.toml { };
          state = "${config.home.homeDirectory}/Library/Application Support/moodle-sync";
          app = "${state}/MoodleSyncLogin.app";
          # Kept outside the bundle: anything added to it after signing breaks the signature.
          appSource = "${state}/.login-app-source";
          label = "com.mmihov.moodle-sync";
          # The moodlemobile:// handler that `moodle-sync login` waits on.
          loginScript = pkgs.writeText "moodle-sync-login.applescript" ''
            on open location theURL
            	do shell script "printf '%s' " & quoted form of theURL & " | ${exe} login --receive >/dev/null 2>&1"
            end open location

            on run
            	display dialog "This helper receives Moodle login tokens. Run moodle-sync login instead." buttons {"OK"} default button 1
            end run
          '';
        in
        {
          options.services.moodle-sync = {
            enable = lib.mkEnableOption "moodle-sync";
            package = lib.mkOption {
              type = lib.types.package;
              default = self.packages.${pkgs.stdenv.hostPlatform.system}.default;
              description = "The moodle-sync package to use.";
            };
            settings = lib.mkOption {
              type = toml.type;
              default = { };
              example = lib.literalExpression ''
                {
                  site = "https://moodle.example.edu";
                  root = "~/Documents/uni";
                  skip = [ "ABC-101" ];
                }
              '';
              description = ''
                Written to `$XDG_CONFIG_HOME/moodle-sync/config.toml`; see config.example.toml.
                Leave empty to manage that file yourself.
              '';
            };
          };

          config = lib.mkIf cfg.enable {
            home.packages = [ cfg.package ];

            xdg.configFile."moodle-sync/config.toml" = lib.mkIf (cfg.settings != { }) {
              source = toml.generate "moodle-sync-config.toml" cfg.settings;
            };

            launchd.agents.moodle-sync = {
              enable = true;
              config = {
                Label = label;
                ProgramArguments = [
                  exe
                  "sync"
                ];
                StartCalendarInterval = builtins.genList (i: {
                  Hour = i * 3;
                  Minute = 0;
                }) 8;
                RunAtLoad = true;
                EnvironmentVariables.XDG_CONFIG_HOME = config.xdg.configHome;
                StandardOutPath = "${state}/logs/sync.log";
                StandardErrorPath = "${state}/logs/sync.log";
              };
            };

            # osacompile and lsregister are macOS tools that can't run in the Nix sandbox,
            # so the URL handler is built at activation, and only when its script changes.
            home.activation.moodleSyncLogin = lib.hm.dag.entryAfter [ "writeBoundary" ] ''
              if [[ "$(cat "${appSource}" 2>/dev/null)" != "${loginScript}" ]]; then
                run mkdir -p "${state}/logs"
                run rm -rf "${app}"
                run /usr/bin/osacompile -o "${app}" ${loginScript}
                run /usr/bin/plutil -replace CFBundleIdentifier -string ${label}.login "${app}/Contents/Info.plist"
                run /usr/bin/plutil -replace LSUIElement -bool true "${app}/Contents/Info.plist"
                run /usr/bin/plutil -replace CFBundleURLTypes -json '[{"CFBundleURLName":"Moodle login token","CFBundleURLSchemes":["moodlemobile"]}]' "${app}/Contents/Info.plist"
                run /usr/bin/codesign --force --sign - "${app}"
                run /System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "${app}"
                run --quiet sh -c 'echo "$1" > "$2"' _ ${loginScript} "${appSource}"
              fi
            '';
          };
        };
    };
}
