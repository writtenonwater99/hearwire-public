"""The release check for private details, run against this checkout and planted fixtures.

Owner-specific words never live in the repository: the script reads them from a pattern file
outside it, so these tests plant a made-up token through a temporary pattern file."""
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest

from suite_support import WAIT_TIMEOUT

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "tools" / "scripts" / "check-private-identifiers.sh"
TOKEN = "zz-private-fixture"

pytestmark = pytest.mark.skipif(not (shutil.which("sh") and shutil.which("git")), reason="needs sh and git")


def run(checkout, *args, home=None, patterns=None):
    env = dict(os.environ)
    env.pop("HEARWIRE_PRIVATE_PATTERNS", None)
    if home is not None:
        env["HOME"] = str(home)
    if patterns is not None:
        env["HEARWIRE_PRIVATE_PATTERNS"] = str(patterns)
    return subprocess.run(["sh", str(SCRIPT), str(checkout), *args], capture_output=True, text=True,
                          env=env, timeout=WAIT_TIMEOUT * 6)


def checkout(path):
    def git(*args):
        subprocess.run(["git", "-C", str(path), "-c", "user.name=Test", "-c", "user.email=test@example.com",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True)

    git("init", "-q")
    (path / "tools" / "scripts").mkdir(parents=True)
    return git


def test_tracked_files_hold_no_private_details():
    if subprocess.run(["git", "-C", str(ROOT), "rev-parse", "--is-inside-work-tree"],
                      capture_output=True).returncode:
        pytest.skip("not a git checkout")
    result = run(ROOT)
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_script_carries_no_owner_words():
    text = SCRIPT.read_text(encoding="utf-8")
    assert "private-identifiers.txt" in text and "HEARWIRE_PRIVATE_PATTERNS" in text
    # Owner words come only from the external file: no assembled literals, no descriptions of them.
    assert not re.search(r"""["'][\w-]+["']{2}[\w-]+["']""", text)
    assert "machine alias" not in text and "audio device" not in text


def test_a_planted_word_is_found_in_any_case_joined_form_and_file_name(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = checkout(repo)
    (repo / "notes.md").write_text("The hub is " + TOKEN.upper() + ".\n", encoding="utf-8")
    (repo / "config.py").write_text("HOST = 'hub_" + TOKEN + "2'\n", encoding="utf-8")
    (repo / (TOKEN + ".txt")).write_text("nothing inside\n", encoding="utf-8")
    (repo / "plain.md").write_text("A zz-private reference and the account writtenonwater99.\n", encoding="utf-8")
    git("add", ".")
    patterns = tmp_path / "patterns.txt"
    patterns.write_text("# one extended regex per line\r\n\r\n" + TOKEN + "  \r\n", encoding="utf-8")

    result = run(repo, home=tmp_path, patterns=patterns)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "notes.md:1:" in result.stdout and "config.py:1:" in result.stdout
    assert TOKEN + ".txt:(file name):" in result.stdout and "plain.md" not in result.stdout

    # Without a pattern file the generic checks still run, and say so.
    result = run(repo, home=tmp_path)
    assert result.returncode == 0 and "generic checks only" in result.stdout, result.stdout + result.stderr

    # The default location outside the repository is read when the variable is not set.
    (tmp_path / ".config" / "hearwire").mkdir(parents=True)
    shutil.copy(patterns, tmp_path / ".config" / "hearwire" / "private-identifiers.txt")
    result = run(repo, home=tmp_path)
    assert result.returncode == 1 and "notes.md:1:" in result.stdout, result.stdout + result.stderr

    # A named pattern file that cannot be read stops the check instead of passing it.
    result = run(repo, home=tmp_path, patterns=tmp_path / "missing.txt")
    assert result.returncode == 2


def test_generic_patterns_catch_paths_names_addresses_and_files(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = checkout(repo)
    back, drive = "\\", "D:"
    hits = {
        "win.md": "Saved in C:" + back + "USERS" + back + "jdoe" + back + "notes",
        "slash.md": "Saved in c:/Users/" + "jdoe/notes",
        "mac.md": "Open /Users" + "/jdoe/Library",
        "drive.md": "Clone to " + drive + back + "projects" + back + "hw",
        "tail.md": "Pair with https://box.tailc0ffee" + ".ts.net",
        "mail.md": "Write to zz-person" + "@mailbox.zz",
        "key.md": "-----BEGIN OPENSSH " + "PRIVATE KEY-----",
        "pc.md": "Built on DESKTOP-" + "AB12CD3 last week",
    }
    quiet = {
        "fine.md": "C:" + back + "Users" + back + "alice" + back + "x and /Users/" + "me/x and hub.example" + ".ts.net "
                   "and hello" + "@hearwire.com and C:" + back + "Program Files",
    }
    for name, text in {**hits, **quiet}.items():
        (repo / name).write_text(text + "\n", encoding="utf-8")
    (repo / "settings.json.bak").write_text("{}\n", encoding="utf-8")
    (repo / "logs").mkdir()
    (repo / "logs" / "speaker.LOG").write_text("ok\n", encoding="utf-8")
    git("add", ".")

    result = run(repo, home=tmp_path)
    assert result.returncode == 1, result.stdout + result.stderr
    for name in hits:
        assert name + ":1:" in result.stdout, (name, result.stdout)
    assert "fine.md" not in result.stdout
    assert "settings.json.bak:(file name):" in result.stdout and "logs/speaker.LOG:(file name):" in result.stdout


def test_an_allowed_hit_hides_only_its_own_text_and_a_revision_is_checked_as_committed(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git = checkout(repo)
    notes = repo / "notes.md"
    notes.write_text("First " + TOKEN + "-a.\nLater " + TOKEN + "-b.\n", encoding="utf-8")
    git("add", ".")
    patterns = tmp_path / "patterns.txt"
    patterns.write_text(TOKEN + "-[ab]\n", encoding="utf-8")
    (repo / "tools" / "scripts" / "private-identifiers-allow.txt").write_text(
        # The allow list is tracked and checked too, so its entry must not spell the word out.
        "# the first one is a fixture\nnotes.md fixture-a$\n", encoding="utf-8")

    result = run(repo, home=tmp_path, patterns=patterns)
    assert result.returncode == 1 and "notes.md:2:" in result.stdout and "notes.md:1:" not in result.stdout

    git("add", ".")
    git("commit", "-q", "-m", "fixture")
    notes.write_text("First " + TOKEN + "-a.\n", encoding="utf-8")
    assert run(repo, home=tmp_path, patterns=patterns).returncode == 0
    result = run(repo, "HEAD", home=tmp_path, patterns=patterns)
    assert result.returncode == 1 and "notes.md:2:" in result.stdout, result.stdout + result.stderr
    assert run(repo, "no-such-revision", home=tmp_path, patterns=patterns).returncode == 2
