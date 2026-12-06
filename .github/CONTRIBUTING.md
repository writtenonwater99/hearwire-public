# Contributing

Changes that make local playback more reliable, improve privacy or security, fix an integration or document a reproducible setup are welcome. For platform-specific changes, include the OS, agent and runtime versions you verified.

Use a checkout virtual environment with the locked dev dependencies. Creating it can download Python and packages. Run the suite from the checkout with:

- Windows `.venv/Scripts/python.exe -m pytest -q`
- macOS, Linux and WSL `.venv/bin/python -m pytest -q`

Run `tools/scripts/verify_fresh_install.py` with the same interpreter for installer and privacy changes. Keep tests independent of audio hardware, SSH, external network access and real agent settings. The fresh-install verifier uses loopback for its isolated network checks.

Before a release, run `sh tools/scripts/check-private-identifiers.sh . HEAD`. It fails when a tracked file or file name holds a personal path, host name, address, key or log file, or any word listed, one pattern per line, in your own pattern file outside the repository (`HEARWIRE_PRIVATE_PATTERNS`, else `~/.config/hearwire/private-identifiers.txt`).

A security proof test should assert the intended safe behavior and cite the review finding ID. For a fix, keep its proof as a passing regression test that verifies the agreed behavior.

Hooks run in users’ agents. They must exit successfully, produce output only for typed voice commands, and never wait on the network. Keep private configuration, transcripts, recordings and exported voice models out of commits. Document the source and license of new dependencies and assets.

Questions: hello@hearwire.com.
