# moodle-sync

Mirrors this semester's Moodle courses into a local folder (e.g. iCloud Drive), `<root>/<COURSE>/`,
every 3 hours via launchd. macOS only.

## Setup (home-manager)

```nix
# flake inputs
moodle-sync.url = "github:MihailMihov/moodle-sync";

# home.nix
imports = [ inputs.moodle-sync.homeModules.default ];
services.moodle-sync = {
  enable = true;
  settings = {
    site = "https://moodle.example.edu";
    root = "~/Library/Mobile Documents/com~apple~CloudDocs/courses";
    skip = [ "ABC-101" ];
  };
};
```

See `config.example.toml` for all settings. Without `settings`, write
`~/.config/moodle-sync/config.toml` yourself.

The module installs `moodle-sync`, a LaunchAgent, and `MoodleSyncLogin.app` (the
`moodlemobile://` handler that receives the login token). Then:

```zsh
moodle-sync login                        # sign in in the browser; token goes to the Keychain
moodle-sync sync --bootstrap --dry-run   # check what would be added
moodle-sync sync --bootstrap             # first real run: adopts existing files
```

Login uses Moodle's mobile app flow, so the site must have mobile services enabled. When the token
expires you get a notification; run `moodle-sync login` again.

## What gets synced

- Every enrolled course that started this semester, except those in `skip`.
- Files, folders and assignment attachments, named after their Moodle title, in per-section folders:
  `General`, `Week NN - 07-13 Sep` (Moodle's default week titles), `Week NN - <title>` (sections
  titled "Week N ..."), otherwise the section title. Existing `Week NN ...` folders are reused.
- Links from the course, followed one level: PDFs and Google Drive files are downloaded, GitHub
  repos are mirrored into `<COURSE>/<repo>/`. Anything else is skipped once and remembered.
- `hooks`: commands printing `{"url": ..., "dest": ...}` JSON lines, for files Moodle only
  links to indirectly (e.g. slides listed in a course's GitHub README).

Nothing is ever deleted, and files you delete or move are not downloaded again. If a file changes
upstream, an untouched local copy is replaced (old one kept in `backups/`); an edited copy is kept
and the new version is saved next to it as `<name> (updated YYYY-MM-DD).pdf`. Identical content
from another section or source is not copied twice.

State, logs and backups live in `~/Library/Application Support/moodle-sync/`.

```zsh
launchctl kickstart gui/$UID/com.mmihov.moodle-sync   # run now
tail -f ~/Library/Application\ Support/moodle-sync/logs/sync.log
nix shell nixpkgs#python3 -c python3 -m unittest test_moodle_sync
```
