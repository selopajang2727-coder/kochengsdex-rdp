# Changelog

## v3.3.0 - Two-phase npm install (ignore-scripts + per-package rebuild)

- Root cause of `npm ci gagal dengan exit code 1` for projects containing
  packages like `@tensorflow/tfjs-node`: the publisher ships no Windows
  prebuilt binary (404 for every Node version), so npm falls back to a
  source compile that needs Visual Studio Build Tools, which the
  GitHub Windows runner image does not provide. One failing lifecycle
  script aborted the entire install.
- Installs now run in two phases: `npm ci --ignore-scripts` downloads and
  extracts everything first, then lifecycle scripts are rebuilt per
  package (`npm rebuild <name>`). A package whose script cannot succeed
  on the runner is reported as degraded (with the first fatal npm error)
  instead of failing the whole install.
- Added a validating phase: after install, every direct dependency must
  resolve and load (degraded packages are warnings, missing ones fail).
- Lockfile/manifest mismatch is detected before installing and repaired
  in a controlled way (`npm install --package-lock-only`); the lockfile
  is never deleted and there is no blind `npm install` fallback.
- The npm cache now lives in persistent session storage
  (`C:\KochengsdexData\npm-cache`, restored/snapshotted with user data)
  and installs use `--prefer-offline`; browser downloads are directed to
  persistent caches as well.
- Koch Runner selects a Node version satisfying the project's
  `engines.node` from the runner toolcache when the PATH default is too
  old, records the Node version in the dependency state file (mismatched
  `node_modules` are reinstalled), and surfaces the first fatal npm
  error lines instead of a bare exit code.

## v3.2.0 - Dependency install resilience

- Fixed a session-killing failure in setup.ps1: recursive `Get-ChildItem`
  in the persistent-change fingerprint could terminate the whole desktop
  session when files changed underneath it during an install. The
  fingerprint now walks with per-directory guards, skips regenerable
  folders (node_modules/.venv) during the walk, and never aborts the
  session on error.
- Dependency installs in Koch Runner now honor shutdown (terminating the
  package-manager process tree and reporting `interrupted`), use a
  1800-second timeout, are locked against concurrent installs, and count
  packages on the same top-level basis as the npm lockfile so progress
  no longer shows done == total while still linking.
- When a session is about to expire during an active install, setup.ps1
  requests a bounded panel grace extension (max 15 minutes per install)
  instead of killing the install mid-write.
- Koch Runner graceful shutdown now waits for the command worker to
  report its final status before exiting.

## v3.1.0 - Panel persistent storage

- Persistent RDP data is now stored as one zip archive in Kochengsdex panel
  storage instead of `persistent-data/` in the GitHub repository. The runner
  restores and saves snapshots through the authenticated panel agent API.
- Removed the secret-file filter and `PERSISTENT_INCLUDE_SECRETS`; personal
  files, bot sessions, databases and `.env` never enter Git, so GitHub push
  protection cannot block a session.
- Fixed missing-path `Get-ChildItem` failures during provisioning and made the
  snapshot upload clean up its temporary staging folder.
- Backups and restores now operate on panel archive copies.

## v3.0.0 - Kochengsdex

- Rebranded the project to Kochengsdex (workflow, logs, account,
  hostname, wallpaper and documentation).
- Added a 4K minimal wallpaper applied through machine policy and a one-time
  per-user logon task, so it persists after restarts.
- Added a lightweight performance profile: telemetry, diagnostics, search
  indexing, Superfetch, Xbox services and consumer content are disabled while
  Remote Desktop, audio, clipboard and networking stay untouched.
- Connection details are printed only after Remote Desktop is verified as
  listening, including username, password, IP, port and ready state.
- Fixed empty `SESSION_MINUTES` ending the session immediately, unsafe session
  lengths, missing Tailscale readiness, unverified RDP state and fragile
  `connection.json` publishing.
- Added `tests/validate.ps1` for static validation of the setup script, workflow,
  branding, wallpaper and connection payload.

## v2

SAFE MODE NO ADMIND YA
