import importlib.util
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

BASE = '74773079'
ROOT = Path(__file__).resolve().parent


def git_file(path, revision=BASE):
    return subprocess.check_output(['git', 'show', f'{revision}:{path}'], cwd=ROOT)


@pytest.fixture
def baseline(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, 'path', sys.path[:])
    modules = []
    for name, source in (('routing', 'hook/routing.py'), ('install_user', 'install_user.py'),
                         ('diagnostics', 'diagnostics.py'), ('hub_store', 'hub_store.py')):
        path = tmp_path / (name + '.py')
        path.write_bytes(git_file(source))
        spec = importlib.util.spec_from_file_location('previous_' + name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    routing, installer, doctor, store = modules
    installer.routing = doctor.routing = routing
    doctor.installer = installer
    return installer, doctor, store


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

        dry = invoke(*flags, '--dry-run')
        installed = invoke(*flags)
        wsl = win and flags == ('--hub-serve',)
        if wsl:
            (checkout / '.wsl-hub').write_text('FixtureDistro', encoding='utf-8')
        result = None
        if installed[0] is None:
            values = mod.routing.load(config, env={})
            for name, value in zip(('settings', 'host', 'device', 'directory', 'error'), values):
                patch.setattr(doctor.routing, name, value)
            result = doctor.report(checkout, lambda: True, checkout / 'off')
        before = layout()
        uninstall = invoke('--uninstall', *(('--hub-serve',) if wsl else ()))
        after = layout()
    shutil.rmtree(base)
    return dry, installed, result, before, uninstall, after, services.actions


@pytest.mark.parametrize('platform,flags', [
    ('win32', ()), ('win32', ('--hub', 'fixture')), ('win32', ('--no-speaker', '--hub', 'fixture')),
    ('win32', ('--hub-serve',)), ('linux', ()), ('linux', ('--hub', 'fixture')),
    ('linux', ('--no-speaker', '--hub', 'fixture')), ('linux', ('--hub-serve',)),
    ('linux', ('--hub-serve', '--no-speaker')), ('linux', ('--hub-serve', '--hub-speaker')),
    ('darwin', ()), ('darwin', ('--hub', 'fixture')), ('darwin', ('--no-speaker', '--hub', 'fixture')),
    ('darwin', ('--hub-serve',)),
])
def test_existing_install_uninstall_identity_and_doctor_match(platform, flags, baseline, tmp_path, monkeypatch, capsys):
    base = tmp_path / 'sandbox'
    old = exercise(*baseline, base, platform, flags, monkeypatch, capsys)
    current = exercise(install_user, diagnostics, hub_store, base, platform, flags, monkeypatch, capsys)
    assert current == old


def test_wsl_wrapper_and_tray_files_are_identical_to_the_previous_version():
    assert git_file('install-wsl-hub.ps1', 'HEAD') == git_file('install-wsl-hub.ps1')
    delegate = b'& ' + bytes((34,)) + b'$PSScriptRoot/install-wsl-hub.ps1' + bytes((34,)) + b' @installArgs'
    lines = [line.strip() for line in git_file('install.ps1').splitlines()]
    current = [line.strip() for line in (ROOT / 'install.ps1').read_bytes().splitlines()]
    assert lines[lines.index(delegate):][:2] == current[current.index(delegate):][:2] == [delegate, b'exit $LASTEXITCODE']
    result = subprocess.run(['git', 'diff', '--exit-code', BASE, 'HEAD', '--', 'desktop/windows'], cwd=ROOT, capture_output=True)
    assert result.returncode == 0, result.stdout.decode(errors='replace')
