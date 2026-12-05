'''Existing installs keep their install, upgrade, doctor and uninstall identity on every platform.

These used to diff against modules checked out from an old git revision; that baseline aged
out as features moved on. The invariants are now self-contained: an install is deterministic,
re-running the installer over an existing install (an upgrade) leaves the same layout and
services, doctor sees the same result, a dry run writes nothing, and uninstall removes the
services it registered.'''
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

import delivery_receipts
import diagnostics
import hub_store
import install_user
import windows_acl

class Services:
    def __init__(self):
        self.actions = []
        self.tasks = {}
        self.active = set()
        self.enabled = set()

    def run(self, argv, **options):
        if isinstance(argv, str):
            assert argv == 'ver' and options.get('shell') is True, f'Unexpected shell command {argv!r}'
            output = 'Microsoft Windows [Version 10.0.22631.0]' + chr(10)
            if not any(options.get(key) for key in ('text', 'encoding', 'errors', 'universal_newlines')):
                output = output.encode('ascii')
            return subprocess.CompletedProcess(argv, 0, output)
        assert isinstance(argv, (list, tuple)) and argv, f'Expected command arguments, got {argv!r}'
        argv = list(argv)
        self.actions.append(argv)
        rc, output = 0, b''
        if argv[:2] == ['powershell', '-NoProfile']:
            assert 'install-wsl-hub.ps1' in argv[5]
        elif argv[0] == 'powershell.exe':
            env = options['env']
            if 'Register-ScheduledTask' in argv[-1]:
                command, arguments = (escape(env[key]) for key in ('HW_EXE', 'HW_ARGS'))
                self.tasks[env['HW_TASK']] = (f'<Task><Actions><Exec><Command>{command}</Command>'
                    f'<Arguments>{arguments}</Arguments></Exec></Actions></Task>').encode()
                self.actions.append((env['HW_TASK'], env['HW_EXE'], env['HW_ARGS'], env['HW_REPLACE']))
            else:
                assert 'Stop-Process' in argv[-1]
                self.actions.append(env['HW_MATCH'])
        elif argv[0] == 'schtasks':
            _, verb, _, task, *_ = argv
            if verb == '/Query':
                rc, output = (0, self.tasks[task]) if task in self.tasks else (1, b'')
            elif verb == '/Delete':
                del self.tasks[task]
            else:
                assert verb == '/End'
        elif argv[:2] == ['systemctl', '--user']:
            verb, name = argv[2], argv[-1]
            if verb == 'is-enabled':
                output = 'enabled' if name in self.enabled else 'not-found'
            elif verb == 'is-active':
                output = 'active' if name in self.active else 'inactive'
            elif verb == 'enable':
                self.enabled.add(name)
            elif verb == 'disable':
                self.enabled.discard(name)
                if '--now' in argv:
                    self.active.discard(name)
            elif verb == 'restart':
                self.active.add(name)
            elif verb == 'stop':
                self.active.discard(name)
            else:
                assert verb == 'daemon-reload'
        elif argv[0] == 'launchctl':
            assert argv[1] in ('bootout', 'bootstrap'), argv
        else:
            assert (len(argv) == 3 and Path(argv[0]).name in ('python', 'python.exe')
                    and Path(argv[1]).name == 'hearwire.py' and argv[2] == 'test'), argv
        return subprocess.CompletedProcess(argv, rc, output, b'')


def test_service_fake_handles_the_windows_version_shell_command(monkeypatch):
    services = Services()
    monkeypatch.setattr(subprocess, 'run', services.run)
    version = subprocess.check_output('ver', shell=True, text=True, encoding='locale')
    assert version.strip() == 'Microsoft Windows [Version 10.0.22631.0]'
    with pytest.raises(AssertionError, match='Unexpected shell command'):
        subprocess.check_output('ver & whoami', shell=True, text=True)


def exercise(mod, doctor, store, base, platform, flags, monkeypatch, capsys):
    home, checkout = base / 'home', base / 'Hearwire café'
    services = Services()
    for folder in (home, checkout, base / 'system/System32'):
        folder.mkdir(parents=True)
    (base / 'system/System32/conhost.exe').touch()
    config = checkout / 'config.local.json'
    with monkeypatch.context() as patch:
        patch.setattr(sys, 'platform', platform)
        patch.setattr(os, 'getuid', lambda: 1001, raising=False)
        patch.setattr(Path, 'home', classmethod(lambda cls: home))
        patch.setattr(subprocess, 'run', services.run)
        patch.setattr(shutil, 'which', lambda *a, **kw: None)
        patch.setitem(sys.modules, 'hub_store', store)
        patch.setattr(doctor, 'hub_store', store)
        patch.setattr(store.time, 'time', lambda: 1700000000.0)
        patch.setenv('SystemRoot', str(base / 'system'))
        patch.setenv('LOCALAPPDATA', str(home / 'Local'))
        patch.setenv('CLAUDE_CONFIG_DIR', str(home / 'claude'))
        patch.setenv('CODEX_HOME', str(home / 'codex'))
        for env in ('HEARWIRE_RELAY_HOST', 'HEARWIRE_RELAY_ME', 'HEARWIRE_CONFIG', 'PULSE_SERVER'):
            patch.delenv(env, raising=False)
        win = platform == 'win32'
        patch.setattr(mod, 'WINDOWS', win)
        patch.setattr(mod, 'ROOT', checkout)
        patch.setattr(mod, 'PY', str(checkout / ('.venv/Scripts/python.exe' if win else '.venv/bin/python')))
        patch.setattr(mod.routing, 'default_device', lambda: 'fixture-pc')
        patch.setattr(mod.routing, 'machine_form', lambda: 'desktop')
        patch.setattr(mod, 'systemd_session', lambda: True)
        patch.setattr(mod, 'harden_windows_install', lambda: None)
        for name in ('preflight', 'models', 'install_voice_assets'):
            patch.setattr(mod, name, lambda *a, label=name: services.actions.append(label))
        patch.setattr(windows_acl, 'check_path', lambda *a, **kw: True)
        patch.setattr(delivery_receipts.Ledger, 'uninstall', lambda self: True)
        releases = {'win32': '10', 'linux': '6.12.0', 'darwin': '24.0.0'}
        patch.setattr(doctor.platform, 'release', lambda: releases[platform])
        patch.setattr(doctor.platform, 'machine', lambda: 'AMD64' if win else 'x86_64')
        patch.setattr(doctor, 'wake_report', lambda root: {})
        patch.setattr(doctor, 't3_send_json_status', lambda: '')
        patch.setattr(doctor.ctypes.util, 'find_library', lambda n: 'fixture library')
        patch.setattr(doctor.audio_route, 'resolve_output', lambda *a: 0)
        audio = {'name': 'Fixture audio'}
        patch.setitem(sys.modules, 'sounddevice', SimpleNamespace(query_devices=lambda *a, **kw: audio if a or kw else [audio]))

        def probe(argv, **kwargs):
            assert isinstance(argv, list) and argv, f'Unexpected doctor probe {argv!r}'
            services.actions.append(argv)
            wsl = ['wsl.exe', '-d', 'FixtureDistro', '--exec']
            script = 'cd "$HOME/hearwire-main" && exec .venv/bin/python hearwire.py doctor --json'
            if argv == [*wsl, 'sh', '-c', script]:
                return True, json.dumps(dict(version=1, next=None))
            if argv[0] == 'ssh':
                from remote_relay import SSH

                assert argv == [*SSH, 'fixture', 'true'], argv
            else:
                assert argv in (
                    [*wsl, 'true'],
                    ['schtasks', '/Query', '/TN', 'Hearwire speaker', '/XML'],
                    ['launchctl', 'print', 'gui/1001/hearwire-speaker'],
                    ['systemctl', '--user', 'is-active', 'hearwire-speaker'],
                    ['systemctl', '--user', 'is-active', 'hearwire-hub'],
                    ['systemctl', '--user', 'is-active', 'hearwire-phone'],
                    ['tailscale', 'serve', 'status'],
                ), argv
            return True, str(checkout) + ' 127.0.0.1:3790'

        patch.setattr(doctor, 'probe', probe)

        def invoke(*args):
            patch.setattr(sys, 'argv', ['install_user.py', '--no-hooks', *args])
            error = None
            try:
                mod.main()
            except mod.Problem as exc:
                error = str(exc)
            return error, capsys.readouterr().out

        def layout():
            entries = list(base.rglob('*'))
            files = {str(p.relative_to(base)): p.read_bytes() for p in entries if p.is_file()}
            directories = {str(p.relative_to(base)) for p in entries if p.is_dir()}
            acls = {str(p.relative_to(base)): windows_acl.descriptor(p) for p in entries} if win and os.name == 'nt' else {}
            return files, directories, acls, services.tasks.copy(), services.enabled.copy(), services.active.copy()

        empty = layout()
        dry = invoke(*flags, '--dry-run')
        after_dry = layout()
        installed = invoke(*flags)
        wsl = win and flags == ('--hub-serve',)
        if wsl:
            (checkout / '.wsl-hub').write_text('FixtureDistro', encoding='utf-8')
        result = upgraded_result = upgrade = None
        before = layout()
        if installed[0] is None:
            values = mod.routing.load(config, env={})
            for name, value in zip(('settings', 'host', 'device', 'directory', 'error'), values):
                patch.setattr(doctor.routing, name, value)
            result = doctor.report(checkout, lambda: True, checkout / 'off')
            upgrade = invoke(*flags)              # the installer run again over the existing install
            upgraded = layout()
            upgraded_result = doctor.report(checkout, lambda: True, checkout / 'off')
        else:
            upgraded = before
        uninstall = invoke('--uninstall', *(('--hub-serve',) if wsl else ()))
        after = layout()
    shutil.rmtree(base)
    return dict(empty=empty, dry=dry, after_dry=after_dry, installed=installed, result=result,
                before=before, upgrade=upgrade, upgraded=upgraded, upgraded_result=upgraded_result,
                uninstall=uninstall, after=after, actions=services.actions)


@pytest.mark.parametrize('platform,flags', [
    ('win32', ()), ('win32', ('--hub', 'fixture')), ('win32', ('--no-speaker', '--hub', 'fixture')),
    ('win32', ('--hub-serve',)), ('linux', ()), ('linux', ('--hub', 'fixture')),
    ('linux', ('--no-speaker', '--hub', 'fixture')), ('linux', ('--hub-serve',)),
    ('linux', ('--hub-serve', '--no-speaker')), ('linux', ('--hub-serve', '--hub-speaker')),
    ('darwin', ()), ('darwin', ('--hub', 'fixture')), ('darwin', ('--no-speaker', '--hub', 'fixture')),
    ('darwin', ('--hub-serve',)),
])
def test_existing_install_upgrade_uninstall_identity_and_doctor(platform, flags, tmp_path, monkeypatch, capsys):
    base = tmp_path / 'sandbox'
    first = exercise(install_user, diagnostics, hub_store, base, platform, flags, monkeypatch, capsys)
    again = exercise(install_user, diagnostics, hub_store, base, platform, flags, monkeypatch, capsys)
    assert again == first                                   # installs the same way every time
    assert first['after_dry'] == first['empty']              # a dry run writes nothing
    assert first['dry'][0] == first['installed'][0]          # and refuses exactly what install refuses
    if first['installed'][0] is None:
        assert first['upgrade'][0] is None
        assert first['before'] != first['empty']             # the install really wrote something
        assert first['result'] is not None
        # upgrade identity: files, scheduled tasks and services are unchanged by a re-install
        assert first['upgraded'] == first['before']
        assert first['upgraded_result'] == first['result']
    else:
        assert first['before'] == first['empty']
    assert first['uninstall'][0] is None
    files, _dirs, _acls, tasks, enabled, active = first['after']
    assert not tasks and not enabled and not active          # every registered service is gone
    assert not any(name.endswith(('.service', '.plist')) for name in files)
