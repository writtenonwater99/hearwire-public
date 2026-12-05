"""Task Scheduler state and rollback for the native hub's per-user tasks."""
import json
import os
import subprocess
from typing import NamedTuple

from install_paths import Problem


# The COM API distinguishes a missing task from a failed or denied lookup,
# independently of the scheduler's display language.
LOOKUP = r"""
$scheduler = New-Object -ComObject 'Schedule.Service'
$scheduler.Connect()
$folder = $scheduler.GetFolder('\')
$task = $null
try { $task = $folder.GetTask($env:HW_TASK) } catch {
    $reason = $_.Exception
    while ($null -ne $reason.InnerException) { $reason = $reason.InnerException }
    if ($reason.HResult -ne -2147024894) { throw }  # ERROR_FILE_NOT_FOUND
}
"""
READ = LOOKUP + """
if ($null -eq $task) { Write-Output 'null'; exit }
@{ xml = [string]$task.Xml; enabled = [bool]$task.Enabled;
   state = [int]$task.State; instances = [int]$task.GetInstances(0).Count } | ConvertTo-Json -Compress
"""

# Match the full script argument and its service verb, if any. In particular,
# a running doctor or pairing command is not the hub process.
PROCESSES = r"""
$pattern = '(?:^|\s)"?' + [regex]::Escape($env:HW_SCRIPT) + '"?' + [regex]::Escape($env:HW_SUFFIX) + '\s*$'
$processes = @(Get-CimInstance Win32_Process -Filter "Name LIKE 'python%.exe'" |
    Where-Object { $_.CommandLine -and $_.CommandLine -match $pattern })
"""
STOP = LOOKUP + """
if ($null -ne $task -and ($task.State -eq 2 -or $task.GetInstances(0).Count)) { $task.Stop(0) }
""" + PROCESSES + """
# An ended headless console task can leave its Python child behind.
foreach ($process in $processes) {
    Stop-Process -Id $process.ProcessId -Force -ErrorAction SilentlyContinue
    $remaining = Get-Process -Id $process.ProcessId -ErrorAction SilentlyContinue
    if ($remaining -and !$remaining.WaitForExit(2000)) { throw 'The Hearwire process did not stop.' }
}
"""
PROCESS_RUNNING = PROCESSES + '\n$processes.Count'
RESTORE = LOOKUP + """
[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)
$definition = [Console]::In.ReadToEnd()
# Create (2) or update (4), ignoring registration triggers (32). Use the
# interactive token (3) of the user already named in the XML.
$flags = if ($null -eq $task) { 34 } else { 36 }
$folder.RegisterTask($env:HW_TASK, $definition, $flags, $null, $null, 3, $null) | Out-Null
"""
RESTART = LOOKUP + """
if ($null -eq $task) { throw 'The Hearwire task is missing.' }
$enabled = $task.Enabled
try {
    if (!$enabled) { $task.Enabled = $true }
    $task.Run($null) | Out-Null
} finally {
    if (!$enabled) { $task.Enabled = $false }
}
"""


class Task(NamedTuple):
    xml: str
    enabled: bool
    running: bool


def run(command, name, *, data=None, **environment):
    prefix = "$ErrorActionPreference = 'Stop'; [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false); "
    result = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", prefix + command],
        input=data, capture_output=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        env=dict(os.environ, HW_TASK="Hearwire " + name, **environment),
    )
    if result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip().splitlines()
        raise Problem(f"Windows task Hearwire {name}: {detail[0] if detail else 'Task Scheduler returned an error.'}")
    return result.stdout.decode("utf-8-sig").strip()


def read(name, *, settling=False):
    try:
        status = json.loads(run(READ, name))
        if status is None:
            return None
        xml, enabled, state, instances = (status[key] for key in ("xml", "enabled", "state", "instances"))
        if (not isinstance(xml, str) or not xml or type(enabled) is not bool or
                state not in ((1, 2, 3, 4) if settling else (1, 3, 4)) or instances not in (0, 1)):
            raise ValueError("unsupported task state")
        return Task(xml, enabled, bool(instances or state == 4))
    except (KeyError, TypeError, ValueError) as exc:
        if isinstance(exc, Problem):
            raise
        raise Problem(f"The state of Windows task Hearwire {name} cannot be restored safely.") from exc


def process_args(script, args):
    return dict(HW_SCRIPT=str(script), HW_SUFFIX=" " + subprocess.list2cmdline(args) if args else "")


def stop(name, script, args):
    run(STOP, name, **process_args(script, args))


def process_running(name, script, args):
    return int(run(PROCESS_RUNNING, name, **process_args(script, args))) > 0


def restore(name, current, previous):
    if previous is None:
        if current is not None:
            run(LOOKUP + '\n$folder.DeleteTask($env:HW_TASK, 0)', name)
        return
    if current is None or (current.xml, current.enabled) != (previous.xml, previous.enabled):
        run(RESTORE, name, data=previous.xml.encode("utf-8"))
        restored = read(name)
        if restored is None or (restored.xml, restored.enabled) != (previous.xml, previous.enabled):
            raise Problem(f"Windows did not restore the original XML and enabled state of Hearwire {name}.")
    if previous.running:
        run(RESTART, name)
