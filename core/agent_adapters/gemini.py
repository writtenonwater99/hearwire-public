NAME = "Gemini CLI"
HEAR = "AfterAgent final response"
FILENAME = "settings.json"
SCRIPT = "agent_voice.py"
EVENTS = {"AfterAgent": {}}


def directory(home, env):
    return home / ".gemini"
