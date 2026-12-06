# Hearwire

Local text-to-speech voice for AI coding agents. See [README.md](../README.md).

- **Installing Hearwire on this machine:** follow [SETUP.md](../SETUP.md) only when the user asks. Show the dry-run plan first. Ask before downloads, changes to agent settings, background services, admin rights, a password, a login, accepting terms, restarts or permission prompts. Explain how to skip each declined step. Keep `CLAUDE_CONFIG_DIR` and `CODEX_HOME` set to the same values when installing, diagnosing, running the agents or uninstalling. Finish with the spoken test and ask whether the user heard it.
- **Working on the code:** run `.venv/Scripts/python.exe -m pytest -q` (Windows) or `.venv/bin/python -m pytest -q` from the checkout. The tests need no audio device, network or SSH and must not start services or touch the real agent settings.
- Hooks in `hook/` run inside the user's agent: they must exit 0, print nothing unless a typed voice command asks for it, and never wait on the network.

When the user asks to move or mute the spoken voice, run `hearwire devices`, `hearwire switch <device words>`, or `hearwire mute` as needed. For problems, run `hearwire doctor --json` (ask first if it would contact a service or start WSL), explain its suggestions, and ask before applying any fix or making other system changes.

The installer announces this [global agent note](../SETUP.md#global-agent-note) before writing it. An upgrade replaces the three older wordings. `--no-instructions` skips adding the note and removes older versions. Uninstall removes the note when no other Hearwire checkout still uses it.

## Final step after a successful setup

After the first agent reply has played and the user confirms hearing it, run `hearwire doctor` once and pass on its star line if it prints one, offering to star the repository for the user. If it prints none, say nothing about stars.

Follow the [setup consent rules](../SETUP.md#final-step-after-a-successful-setup). Star only on an explicit yes, and only with an existing GitHub CLI login. If they say yes but there is no login or the request fails, give the link from the star line instead. A no ends the exchange. Never star automatically, log in, ask again, or ask during repair or after a reply the user did not hear.

Offering only the [GitHub link](https://github.com/writtenonwater99/hearwire-public) is always an acceptable way to complete this step.
