"""Offline check for the macOS tap LaunchAgent writer."""

from pathlib import PurePosixPath
import plistlib

from install_user import write_tap_agent


def test_tap_launchagent_round_trips_paths(tmp_path):
    # Run the installer's plist writer without building an app or starting launchd.
    plist = tmp_path / "agent.plist"
    app = PurePosixPath('/Users/A & B/<speaker>.app')
    directory = PurePosixPath('/Users/"owner"/<data> & more')
    binary = app / "Contents/MacOS/hearwire-tap"
    write_tap_agent(plist, directory, binary)
    assert plistlib.loads(plist.read_bytes()) == {
        "Label": "hearwire-tap",
        "ProgramArguments": [str(binary), "run"],
        "EnvironmentVariables": {"HEARWIRE_DIR": str(directory)},
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "ProcessType": "Interactive",
        "StandardErrorPath": str(directory / "hearwire-tap.log"),
    }
