# Contributing

Thanks for taking a look. This is a Windows-first project; the installer and
most modules assume Windows APIs.

## Development setup

1. Install the project with the normal installer, or reuse an existing
   OpenJarvis virtualenv.
2. Run the suites:

   ```powershell
   $py = "$env:LOCALAPPDATA\Jarvis\.venv\Scripts\python.exe"
   Push-Location .\app
   & $py -X utf8 -B -m unittest test_phase1 test_phase2 test_phase3 test_phase4 test_phase5 test_settings test_discord_rpc
   & $py -X utf8 -B .\settings_app.py --smoke-test
   Pop-Location
   & $py -X utf8 -B .\installer\test_installer.py
   ```

   The seven app suites total 303 tests and take about two minutes; the Tk
   smoke test builds, saves and reloads all nine Settings pages in a temporary
   folder without touching real settings. The installer suite adds 12 tests and
   the installer's `--full-tests` switch runs all of them.

3. Keep changes consistent with the existing style: standard library first,
   no new runtime dependencies unless the installer adds them to
   `installer/models.json`.

## AI-assisted contributions

Repository-wide guidance for GitHub Copilot (app, coding agent, CLI, and
editor chat) lives in `.github/copilot-instructions.md`. It covers the
architecture, safety/privacy rules, test commands, and release-signing
constraints. Automated agents should read it before editing and still follow
the pull-request rules below.

## Pull requests

- Describe the user-visible behavior and the hardware you tested on.
- Include a test for new routing, installer, or click logic.
- Do not commit logs, screen captures, `.env` files, API keys, model files,
  or generated documents.
- If you touch `overlay/`, update the Apache-2.0 modification header and the
  change list in `NOTICE`.

## Updating the upstream base

1. Pick a new OpenJarvis commit.
2. Update `installer/models.json` (`upstream.commit` / `version`).
3. Rebase the files in `overlay/src/openjarvis/` onto that commit.
4. Run the installer with `-RefreshUpstream` and the full test suite.

## License

By contributing you agree that your changes are licensed under the Apache
License 2.0 (see `LICENSE`).
