"""Exercise the native hub transaction and doctor without Task Scheduler."""
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from xml.sax.saxutils import escape

import pytest

import delivery_receipts
import desktop_control
import diagnostics
import hub_store
import install_user as install
import phone
import windows_acl
import windows_hub_tasks as tasks
from test_product import installer  # noqa: F401


SERVICES = install.services
FLAGS = ('--hub-serve', '--hub-speaker')
HTTPS = 'https://fixture.example.ts.net:8443'
SERVE_STATUS = HTTPS + ' (tailnet only)' + chr(10) + '|-- / proxy http://127.0.0.1:3790'


def task_xml(executable, args, *, label='Fixture', enabled=True):
    return (f'<Task><RegistrationInfo><Description>{escape(label)}</Description></RegistrationInfo>'
            f'<Settings><Enabled>{str(enabled).lower()}</Enabled></Settings>'
            f'<Actions><Exec><Command>{escape(executable)}</Command>'
            f'<Arguments>{escape(args)}</Arguments></Exec></Actions></Task>')


class FakeScheduler:
    def __init__(self, root):
        self.root = root
        self.state = {}
        self.changes = []
        self.queries = []
        self.fail = None
        self.unreadable = None
        self.no_process = set()

    def seed(self, name, *, enabled=True, running=False, foreign=False):
        checkout = self.root.parent / 'other checkout' if foreign else self.root
        script = checkout / install.HUB_UNITS[name]
        exe, args = install.windows_action([str(checkout / '.venv/Scripts/python.exe'), str(script),
                                            *install.SERVICE_ARGS.get(name, [])])
        xml = task_xml(exe, args, label='Preserve café XML', enabled=enabled) + chr(13) + chr(10)
        self.state[name] = tasks.Task(xml, enabled, running)

    def run(self, argv, **kwargs):
        assert isinstance(argv, (list, tuple)) and argv, f'Unexpected subprocess {argv!r}'
        argv = tuple(argv)
        env = kwargs.get('env', {})
        if argv[0] == 'powershell.exe':
            name = env['HW_TASK'].removeprefix('Hearwire ')
            old = self.state.get(name)
            code = argv[-1]
            if code.endswith(tasks.READ):
                self.queries.append(('task', name))
                if self.unreadable == name:
                    return subprocess.CompletedProcess(argv, 1, b'', b'Access is denied')
                data = None if old is None else dict(xml=old.xml, enabled=old.enabled,
                    state=4 if old.running else 3 if old.enabled else 1, instances=int(old.running))
                return subprocess.CompletedProcess(argv, 0, json.dumps(data).encode(), b'')
            if code.endswith(tasks.PROCESS_RUNNING):
                self.queries.append(('process', name))
                assert Path(env['HW_SCRIPT']) == self.root / install.HUB_UNITS[name]
                expected = install.SERVICE_ARGS.get(name, [])
                assert env['HW_SUFFIX'].split() == expected
                return subprocess.CompletedProcess(argv, 0, b'0' if name in self.no_process else b'1', b'')
            if code.endswith(tasks.STOP):
                return self.change(argv, 'stop', name, old._replace(running=False))
            if code.endswith(install.WINDOWS_REGISTER):
                assert env['HW_REPLACE'] == ('yes' if old else 'no')
                assert env['HW_EXE'].endswith('conhost.exe')
                assert env['HW_ARGS'].startswith('--headless ')
                assert ' -AtLogOn -User $user' in code and '-LogonType Interactive -RunLevel Limited' in code
                revised = tasks.Task(task_xml(env['HW_EXE'], env['HW_ARGS'], label='New task'), True, True)
                return self.change(argv, 'register', name, revised)
            if code.endswith(tasks.RESTORE):
                xml = kwargs['input'].decode('utf8')
                return self.change(argv, 'restore', name, tasks.Task(xml, '<Enabled>true</Enabled>' in xml, False))
            if code.endswith(tasks.RESTART):
                return self.change(argv, 'restart', name, old._replace(running=True))
            if '$folder.DeleteTask' in code:
                return self.change(argv, 'discard', name, None)
        if argv[:2] == ('schtasks', '/Delete'):
            return self.change(argv, 'delete', argv[3].removeprefix('Hearwire '), None, **kwargs)
        if argv[:2] == ('schtasks', '/Query') and argv[3] == 'Hearwire background fx':
            return subprocess.CompletedProcess(argv, 1, b'', b'Not found')
        pytest.fail(f'Unexpected subprocess {argv!r}')

    def change(self, argv, action, name, state, *, check=False):
        self.changes.append((action, name))
        if state is None:
            self.state.pop(name, None)
        else:
            self.state[name] = state
        if self.fail == (action, name):
            self.fail = None
            if check:
                raise subprocess.CalledProcessError(7, argv)
            return subprocess.CompletedProcess(argv, 7, b'', b'Fixture task failure')
        return subprocess.CompletedProcess(argv, 0, b'', b'')


@pytest.fixture
def native(installer, tmp_path, monkeypatch):
    monkeypatch.setattr(install, 'WINDOWS', True)
    monkeypatch.setattr(install, 'services', SERVICES)
    monkeypatch.setattr(install, 'PY', str(installer.root / '.venv/Scripts/python.exe'))
    monkeypatch.setattr(install, 'windows_hub_state', lambda *a, **kw: None)
    monkeypatch.setattr(install, 'windows_hub_port_available', lambda: True)
    monkeypatch.setattr(install, 'harden_windows_install', lambda: pytest.fail('legacy hardening'))
    monkeypatch.setattr(windows_acl, 'harden_path', lambda *a, **kw: None)
    monkeypatch.setattr(install, 'systemd_session', lambda: pytest.fail('native install consulted systemd'))
    monkeypatch.setattr(install.routing, 'machine_platform', lambda: 'windows')
    monkeypatch.setattr(install.routing, 'machine_form', lambda: 'desktop')
    monkeypatch.setattr(install.routing, 'default_device', lambda: 'fixture-pc')
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(installer.home / '.claude'))
    monkeypatch.setenv('CODEX_HOME', str(installer.home / '.codex'))
    monkeypatch.setenv('LOCALAPPDATA', str(installer.home / 'AppData/Local'))
    for env in ('HEARWIRE_RELAY_HOST', 'HEARWIRE_RELAY_ME'):
        monkeypatch.delenv(env, raising=False)
    (tmp_path / 'System32').mkdir()
    (tmp_path / 'System32/conhost.exe').touch()
    monkeypatch.setenv('SystemRoot', str(tmp_path))
    scheduler = FakeScheduler(installer.root)
    monkeypatch.setattr(subprocess, 'run', scheduler.run)
    return SimpleNamespace(run=installer, root=installer.root, home=installer.home, scheduler=scheduler,
                           config=installer.root / 'config.local.json')


def standalone(native, *, enabled=True, running=True):
    native.config.write_bytes(b'{"machine":"existing-agent", "device":"fixture-pc", "hub_directory":"spool"}' + bytes((13, 10)))
    root = native.home / 'spool'
    hub_store.initialize(root)
    with hub_store.locked(root):
        hub_store.register(root, 'fixture-pc', 'Prior name', 'windows', 'desktop', 'ssh')
    hub_store.change(root, 'mute')
    marker = native.home / '.hearwire/windows-speaker'
    marker.parent.mkdir()
    marker.write_text(str(native.root), encoding='utf8')
    native.scheduler.seed('speaker', enabled=enabled, running=running)
    return root


def snapshots(native, spool):
    files = (native.config, native.home / '.hearwire/windows-speaker', native.root / 'stop',
             native.home / '.claude/settings.json', native.home / '.claude/CLAUDE.md',
             spool / 'devices.json', spool / 'speaker', spool / 'muted')
    return ({path: path.read_bytes() if path.exists() else None for path in files}, native.scheduler.state.copy())


@pytest.mark.parametrize('phone_audio', [True, False])
def test_new_install_dry_run_install_and_uninstall(native, monkeypatch, capsys, phone_audio):
    flags = (*FLAGS, '--no-hooks', *(('--no-speaker',) if not phone_audio else ()))
    native.run(*flags, '--dry-run')
    out = capsys.readouterr().out
    assert 'register the per-user Hearwire tasks for future logons, then start them immediately.' in out
    assert ('Requires ffmpeg.exe' in out) is phone_audio
    assert 'WSL' not in out and 'systemd' not in out and install.TAILSCALE_SERVE in out
    assert not native.config.exists() and native.run.calls == [] and not native.scheduler.changes
    native.run(*flags, '--check-options')
    assert not native.config.exists() and not native.scheduler.changes
    native.run(*flags)
    expected = {'hub', 'speaker', 'relay'} | ({'phone'} if phone_audio else set())
    assert set(native.scheduler.state) == expected
    assert all(task.enabled and task.running for task in native.scheduler.state.values())
    assert native.run.calls == ['preflight', 'models', 'voices']
    cfg = json.loads(native.config.read_bytes())
    assert cfg['hub_local_speaker'] is cfg['hub_serve'] is True and cfg['phone_render'] is phone_audio
    assert 'device' not in cfg and 'machine' not in cfg
    spool = native.home / '.hearwire'
    assert hub_store.inspect(spool)['speaker'] == 'fixture-pc'
    cleared = []
    monkeypatch.setattr(delivery_receipts.Ledger, 'uninstall', lambda ledger: cleared.append(ledger.root) or True)
    native.run('--no-hooks', '--uninstall', '--dry-run')
    assert set(native.scheduler.state) == expected and not cleared
    native.run('--no-hooks', '--uninstall')
    assert not native.scheduler.state and cleared == [spool]
    assert json.loads(native.config.read_bytes()) == cfg and spool.is_dir()


@pytest.mark.parametrize('barrier, message', [
    ('headless', 'existing headless hub'), ('wsl', 'existing headless hub'), ('relay', 'standalone speaker'),
    ('agent-only', 'standalone speaker'), ('foreign-task', 'another installation'),
    ('foreign-marker', 'another installation'), ('missing-record', 'registration is missing'),
    ('existing-task', 'already has hub or relay'), ('inaccessible-task', 'Access is denied'),
    ('occupied', 'loopback port 3790'), ('bad-path', 'relative to the home folder'),
    ('detached', 'Stop the detached speaker'), ('relay-env', 'Clear the SSH relay overrides'),
])
def test_eligibility_refuses_before_any_write(native, monkeypatch, barrier, message):
    settings = {'headless': {'hub_serve': True}, 'relay': {'hub': 'fixture'},
                'agent-only': {'local_speaker': False}, 'bad-path': {'hub_directory': 'C:/elsewhere'}}
    if barrier in settings:
        native.config.write_text(json.dumps(settings[barrier]), encoding='utf8')
    elif barrier == 'wsl':
        (native.root / '.wsl-hub').touch()
    elif barrier in ('foreign-task', 'missing-record', 'existing-task'):
        native.scheduler.seed('relay' if barrier == 'existing-task' else 'speaker', foreign=barrier == 'foreign-task')
    elif barrier == 'foreign-marker':
        marker = native.home / '.hearwire/windows-speaker'
        marker.parent.mkdir()
        marker.write_text('elsewhere', encoding='utf8')
    elif barrier == 'inaccessible-task':
        native.scheduler.unreadable = 'hub'
    elif barrier == 'occupied':
        monkeypatch.setattr(install, 'windows_hub_port_available', lambda: False)
    elif barrier == 'detached':
        (native.root / 'speaker.pid').touch()
    elif barrier == 'relay-env':
        monkeypatch.setenv('HEARWIRE_RELAY_HOST', 'fixture')
    before = snapshots(native, native.home / '.hearwire')
    for mode in ((), ('--dry-run',), ('--check-options',)):
        with pytest.raises(install.Problem, match=message):
            native.run(*FLAGS, *mode)
        assert snapshots(native, native.home / '.hearwire') == before
        assert native.scheduler.changes == native.run.calls == []


@pytest.mark.parametrize('operation', [('stop', 'speaker'), *[('register', name) for name in install.HUB_UNITS]])
@pytest.mark.parametrize('enabled, running', [(True, True), (False, True), (False, False)])
def test_promotion_rolls_back_bytes_and_task_state(native, operation, enabled, running):
    spool = standalone(native, enabled=enabled, running=running)
    before = snapshots(native, spool)
    native.scheduler.fail = operation
    with pytest.raises(install.Problem, match='Restored the previous configuration'):
        native.run(*FLAGS)
    assert snapshots(native, spool) == before


def test_promotion_preserves_identity_and_phone_delete_rolls_back(native):
    spool = standalone(native)
    speaker = hub_store.records(spool)[0]
    native.run(*FLAGS, '--no-hooks')
    cfg = json.loads(native.config.read_bytes())
    assert (cfg['machine'], cfg['device']) == ('existing-agent', 'fixture-pc')
    assert hub_store.records(spool) == [dict(speaker, transport='local', local_checkout=str(native.root.resolve()))]
    assert (spool / 'muted').read_text().strip() == 'fixture-pc'
    native.scheduler.seed('phone', enabled=False, running=False)
    before = snapshots(native, spool)
    native.scheduler.fail = ('delete', 'phone')
    with pytest.raises(install.Problem, match='Restored the previous configuration'):
        native.run(*FLAGS, '--no-hooks', '--no-speaker')
    assert snapshots(native, spool) == before
    native.run(*FLAGS, '--no-hooks', '--no-speaker')
    assert 'phone' not in native.scheduler.state
    assert set(native.scheduler.state) == {'hub', 'speaker', 'relay'}


@pytest.mark.parametrize('case, detail', [
    ('missing', 'missing'), ('disabled', 'disabled'), ('stopped', 'stopped'),
    ('no-process', 'no running Hearwire process'), ('foreign', 'another installation'),
    ('denied', 'Access is denied'), ('ready', 'are running'),
])
def test_doctor_distinguishes_task_and_process_states(native, case, detail):
    if case != 'missing':
        native.scheduler.seed('hub', enabled=case != 'disabled', running=case != 'stopped', foreign=case == 'foreign')
    if case == 'no-process':
        native.scheduler.no_process.add('hub')
    if case == 'denied':
        native.scheduler.unreadable = 'hub'
    okay, actual = diagnostics.windows_hub_service(native.root, 'hub')
    assert okay is (case == 'ready') and detail in actual
    assert not native.scheduler.changes


@pytest.mark.parametrize('available, phone_audio, ffmpeg, follower, serve_status, url', [
    (False, True, None, False, (False, 'Tailscale is unavailable'), None),
    (True, True, 'ffmpeg.exe', True, (True, SERVE_STATUS), HTTPS),
    (True, False, None, False, (True, SERVE_STATUS), 'https://wrong.example.ts.net:8443'),
    (True, False, None, True, (True, 'No serve config'), 'http://127.0.0.1:3790'),
])
def test_doctor_native_report(native, monkeypatch, available, phone_audio, ffmpeg, follower, serve_status, url):
    cfg = dict(hub_serve=True, hub_local_speaker=True, phone_render=phone_audio, hub_url=url, no_hooks=True)
    native.config.write_text(json.dumps(cfg), encoding='utf8')
    monkeypatch.setattr(diagnostics.routing, 'settings', cfg)
    for name, value in (('host', ''), ('directory', 'spool'), ('device', 'fixture-pc'), ('error', '')):
        monkeypatch.setattr(diagnostics.routing, name, value)
    (native.home / 'spool').mkdir()
    for unit in install.HUB_UNITS:
        native.scheduler.seed(unit, running=unit != 'hub' or available)
    calls = []

    def probe(argv, **kwargs):
        calls.append(argv)
        assert argv == ['tailscale', 'serve', 'status']
        return serve_status

    monkeypatch.setattr(diagnostics, 'probe', probe)
    monkeypatch.setattr(diagnostics, 'wake_report', lambda root: {})
    monkeypatch.setattr(diagnostics, 't3_send_json_status', lambda: '')
    monkeypatch.setattr(diagnostics.audio_route, 'resolve_output', lambda *a: 0)
    monkeypatch.setitem(sys.modules, 'sounddevice', SimpleNamespace(query_devices=lambda *a: {'name': 'Fixture'} if a else []))
    monkeypatch.setattr(windows_acl, 'check_path', lambda path, **kw: True)
    monkeypatch.setattr(phone, 'ffmpeg_path', lambda: ffmpeg)
    monkeypatch.setattr(install, 'windows_hub_port_available', lambda: available)
    monkeypatch.setattr(desktop_control, 'relay_heartbeat_fresh', lambda root: follower)
    checks = {check['id']: check for check in diagnostics.report(native.root, lambda: True, native.root / 'off')['checks']}
    assert calls == [['tailscale', 'serve', 'status']]
    assert checks['hub.service.hub']['status'] == ('ok' if available else 'fail')
    assert checks['hub.port']['status'] == ('skip' if available else 'fail')
    if not available:
        assert 'port is in use' in checks['hub.port']['detail']
    assert checks['hub.local_follower']['status'] == ('ok' if follower else 'fail')
    assert checks['speaker.service']['status'] == 'ok'
    assert checks['hub.permissions']['status'] == 'ok'
    assert checks['hub.service.phone']['status'] == ('ok' if phone_audio else 'skip')
    assert ('hub.ffmpeg' in checks) is phone_audio
    if phone_audio:
        assert checks['hub.ffmpeg']['status'] == ('ok' if ffmpeg else 'fail')
    assert checks['hub.tailscale']['status'] == ('ok' if serve_status == (True, SERVE_STATUS) else 'fail')
    assert checks['hub.tailscale']['fix']['commands'] == [install.TAILSCALE_SERVE]
    assert checks['hub.pairing_url']['status'] == ('ok' if url == HTTPS else 'fail')
