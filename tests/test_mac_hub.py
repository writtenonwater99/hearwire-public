'''Combined macOS role with a private profile and a fake launchd.'''
import json
import os
from pathlib import Path
import plistlib
import subprocess
import sys
from types import SimpleNamespace

import pytest
import diagnostics
import hearwire
import hub
import hub_store as store
import install_user
import phone
from test_hub_speaker import AGENT_FILES, OPT_IN
from test_product import installer  # noqa: F401

REAL_SERVICES = install_user.services
ORIGIN = 'https://hub.private.test:8443'


class Launchd:
    def __init__(self, installer):
        self.install = installer
        self.home, self.checkout = installer.home, installer.root
        self.domain = f'gui/{os.getuid()}'
        self.directory = self.home / 'Library/LaunchAgents'
        self.config = self.checkout / 'config.local.json'
        self.root = self.home / '.hearwire'
        self.loaded = {}
        self.running = set()
        self.clean_exit = None
        self.operations = []
        self.fault = None
        self.partial_bootstrap = False
        self.session = True
        self.unknown = None
        self.foreign = None
        self.exit_wait = 0
        self.pending_exit = None

    def path(self, name):
        return self.directory / f'hearwire-{name}.plist'

    def snapshot(self):
        files = (self.config, *(self.root / n for n in ('devices.json', 'speaker', 'muted')),
                 *(self.home / n for n in AGENT_FILES), *self.directory.glob('*.plist'))
        return {path: path.read_bytes() for path in files if path.is_file()}, self.loaded.copy(), self.running.copy()

    def run(self, argv, **kwargs):
        if list(argv) == [str(self.checkout / '.venv/bin/python'), str(self.checkout / 'hearwire.py'), 'test']:
            return subprocess.CompletedProcess(argv, 0)
        assert argv[0] == 'launchctl', argv
        _, operation, target, *rest = argv
        force = operation == 'kickstart' and target == '-kp'
        if force:
            target, *rest = rest
        assert target == self.domain or target.startswith(self.domain + '/hearwire-')
        name = target.removeprefix(self.domain + '/hearwire-')
        if operation == 'print':
            if name == self.domain:
                return subprocess.CompletedProcess(argv, int(not self.session))
            if self.pending_exit == name:
                self.exit_wait -= 1
                if not self.exit_wait:
                    self.loaded.pop(name)
                    self.running.discard(name)
                    self.pending_exit = None
            if name == self.unknown:
                return subprocess.CompletedProcess(argv, 1, stdout='', stderr='Permission denied')
            if name not in self.loaded:
                return subprocess.CompletedProcess(argv, 113, stdout='', stderr=f'Could not find service {name}')
            program = '/another/checkout/python' if name == self.foreign else install_user.PY
            state = 'running' if name in self.running else 'not running'
            output = f'\tpath = {self.loaded[name]}\n\tprogram = {program}\n\tstate = {state}\n'
            return subprocess.CompletedProcess(argv, 0, stdout=output, stderr='')
        if operation == 'bootstrap':
            path, = map(Path, rest)
            name = path.stem.removeprefix('hearwire-')
            assert path == self.path(name)
            plist = plistlib.loads(path.read_bytes())
            assert plist['Label'] == 'hearwire-' + name
        elif operation == 'debug':
            assert rest == ['--program', '/usr/bin/true', '--', '/usr/bin/true']
            assert name in self.loaded
        else:
            assert operation in ('bootout', 'kickstart') and not rest
        self.operations.append((operation, name))
        if self.fault == (operation, name):
            if kwargs.get('check'):
                if operation == 'bootstrap' and self.partial_bootstrap:
                    self.loaded[name] = path
                    self.running.add(name)
                self.fault = None
                raise subprocess.CalledProcessError(17, argv)
            return subprocess.CompletedProcess(argv, 17)
        if operation == 'bootstrap':
            self.loaded[name] = path
            if plist.get('RunAtLoad'):
                self.running.add(name)
        elif operation == 'debug':
            self.clean_exit = name
        elif operation == 'kickstart':
            assert name in self.loaded
            if force:
                assert self.clean_exit == name
                self.running.discard(name)
                self.clean_exit = None
            else:
                self.running.add(name)
        elif name in self.loaded and self.exit_wait:
            self.pending_exit = name
        else:
            self.loaded.pop(name, None)
            self.running.discard(name)
        return subprocess.CompletedProcess(argv, 0)


@pytest.fixture
def launchd(installer, monkeypatch):
    if not hasattr(os, 'getuid'):
        monkeypatch.setattr(os, 'getuid', lambda: 501, raising=False)
    manager = Launchd(installer)
    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(install_user, 'PY', str(installer.root / '.venv/bin/python'))
    monkeypatch.setattr(install_user, 'services', REAL_SERVICES)
    monkeypatch.setattr(install_user.subprocess, 'run', manager.run)
    monkeypatch.setattr(install_user.time, 'sleep', lambda _: None)
    monkeypatch.setenv('CLAUDE_CONFIG_DIR', str(installer.home / '.claude'))
    monkeypatch.setenv('CODEX_HOME', str(installer.home / '.codex'))
    return manager


@pytest.mark.parametrize('render', [True, False])
def test_mac_hub_installs_and_removes_owned_launch_agents(launchd, capsys, render):
    flags = OPT_IN + ('--no-hooks',) + (() if render else ('--no-speaker',))
    launchd.install(*flags, '--dry-run')
    plan = capsys.readouterr().out
    assert 'per-user LaunchAgent hearwire-hub' in plan and 'systemd' not in plan
    assert ('Requires FFmpeg' in plan) == render
    assert ('would omit the hearwire-phone renderer' in plan) != render
    assert install_user.TAILSCALE_SERVE in plan
    assert launchd.snapshot() == ({}, {}, set()) and launchd.operations == []
    launchd.install(*flags)
    config = json.loads(launchd.config.read_bytes())
    assert config['hub_local_speaker'] and config['phone_render'] == render
    assert 'machine' not in config and 'device' not in config
    [row] = store.records(launchd.root)
    assert (row['platform'], row['transport']) == ('macos', 'local')
    assert store.inspect(launchd.root)['speaker'] == row['id']
    names = {'hub', 'speaker', 'relay'} | ({'phone'} if render else set())
    assert set(launchd.loaded) == names
    for name in names:
        assert plistlib.loads(launchd.path(name).read_bytes()) == {
            'Label': 'hearwire-' + name, 'RunAtLoad': True, 'KeepAlive': {'SuccessfulExit': False},
            'ProgramArguments': [install_user.PY, str(launchd.checkout / install_user.HUB_UNITS[name]),
                                 *install_user.SERVICE_ARGS.get(name, [])],
            'WorkingDirectory': str(launchd.checkout), 'Umask': 0o077,
            'EnvironmentVariables': {'PATH': install_user.MAC_HUB_PATH, 'HOME': str(launchd.home),
                                     'LC_ALL': 'en_US.UTF-8'},
        }
    saved = launchd.config.read_bytes()
    launchd.install('--uninstall', '--no-hooks', '--dry-run')
    assert set(launchd.loaded) == names
    launchd.install('--uninstall', '--no-hooks')
    assert not launchd.loaded and list(launchd.directory.iterdir()) == []
    assert launchd.config.read_bytes() == saved and store.records(launchd.root) == [row]


def standalone(launchd):
    launchd.config.write_bytes(b'{"device":"fixture-desktop","machine":"original-name"}')
    launchd.install('--no-hooks')
    path = launchd.path('speaker')
    path.write_bytes(plistlib.dumps(dict(plistlib.loads(path.read_bytes()), ThrottleInterval=17), fmt=plistlib.FMT_BINARY))


def test_mac_hub_promotes_its_registered_speaker_without_changing_identity(launchd):
    standalone(launchd)
    before = json.loads(launchd.config.read_bytes())
    [record] = store.records(launchd.root)
    launchd.exit_wait = 2
    launchd.install(*OPT_IN, '--no-hooks')
    after = json.loads(launchd.config.read_bytes())
    assert all(before[key] == after[key] for key in ('machine', 'device', 'device_name', 'device_form'))
    assert store.records(launchd.root) == [dict(record, transport='local', local_checkout=str(launchd.checkout.resolve()))]
    launchd.install(*OPT_IN, '--no-speaker', '--no-hooks')
    assert set(launchd.loaded) == {'hub', 'speaker', 'relay'} and not launchd.path('phone').exists()


@pytest.mark.parametrize('reason', ['headless flag', 'headless install', 'remote', 'peer', 'detached',
                                    'domain', 'unknown', 'foreign job', 'foreign program', 'wrong label', 'wrong program', 'missing roster'])
def test_mac_hub_refuses_ineligible_state_before_changes(launchd, reason):
    flags = OPT_IN
    if reason == 'headless flag':
        flags = ('--hub-serve',)
    elif reason in ('headless install', 'remote'):
        cfg = {'hub_serve': True} if reason == 'headless install' else {'hub': 'remote.test'}
        launchd.config.write_text(json.dumps(cfg), encoding='utf-8')
    elif reason == 'peer':
        store.initialize(launchd.root)
        store.register(launchd.root, 'peer', 'Peer', 'linux', 'server', 'ssh')
    elif reason == 'detached':
        (launchd.checkout / 'speaker.pid').touch()
    elif reason == 'domain':
        launchd.session = False
    elif reason == 'unknown':
        launchd.unknown = 'hub'
    elif reason == 'foreign job':
        launchd.loaded['hub'] = launchd.home / 'external.plist'
    else:
        standalone(launchd)
        path = launchd.path('speaker')
        if reason in ('wrong label', 'wrong program'):
            plist = plistlib.loads(path.read_bytes())
            key = 'Label' if reason == 'wrong label' else 'Program'
            plist[key] = 'unrelated'
            path.write_bytes(plistlib.dumps(plist))
        elif reason == 'foreign program':
            launchd.foreign = 'speaker'
        else:
            (launchd.root / 'devices.json').unlink()
    before, operations = launchd.snapshot(), launchd.operations[:]
    errors = []
    for mode in ((), ('--dry-run',), ('--check-options',)):
        with pytest.raises(install_user.Problem) as error:
            launchd.install(*flags, *mode)
        errors.append(str(error.value))
    assert len(set(errors)) == 1
    assert launchd.snapshot() == before and launchd.operations == operations


@pytest.mark.parametrize('loaded', [True, False])
@pytest.mark.parametrize('failed', list(install_user.HUB_UNITS))
def test_mac_hub_restores_bytes_and_loaded_state_after_failed_bootstrap(launchd, loaded, failed):
    standalone(launchd)
    if not loaded:
        launchd.loaded.clear()
        launchd.running.clear()
    (launchd.home / '.codex').mkdir()
    for name in AGENT_FILES:
        (launchd.home / name).write_bytes(b'{"hooks": {}}\n' if name.endswith('.json') else b'Keep this.\r\n')
    before = launchd.snapshot()
    launchd.fault = ('bootstrap', failed)
    launchd.partial_bootstrap = loaded
    with pytest.raises(install_user.Problem, match='exit status 17'):
        launchd.install(*OPT_IN)
    assert launchd.snapshot() == before


def test_mac_hub_rollback_leaves_idle_speaker_loaded(launchd):
    standalone(launchd)
    launchd.running.remove('speaker')
    before = launchd.snapshot()
    launchd.fault = ('bootstrap', 'hub')
    with pytest.raises(install_user.Problem, match='Restored the previous'):
        launchd.install(*OPT_IN, '--no-hooks')
    assert launchd.snapshot() == before
    assert launchd.clean_exit is None


def test_mac_hub_flag_requires_hub_serve(launchd):
    with pytest.raises(install_user.Problem) as error:
        launchd.install('--hub-speaker')
    assert str(error.value) == '--hub-speaker needs --hub-serve'


def test_hub_serve_help_lists_supported_platforms(launchd, capsys):
    with pytest.raises(SystemExit) as exit_info:
        launchd.install('--help')
    assert exit_info.value.code == 0
    help_text = ' '.join(capsys.readouterr().out.split())
    assert ('host the hub on Linux or WSL. With --hub-speaker, set up this computer as hub and speaker '
            'on Linux, macOS or Windows') in help_text


def test_mac_hub_rechecks_launch_agents_after_preparing_assets(launchd, monkeypatch):
    standalone(launchd)
    before = launchd.config.read_bytes(), launchd.operations[:]
    monkeypatch.setattr(install_user, 'install_voice_assets', lambda _: launchd.loaded.clear())
    with pytest.raises(install_user.Problem, match='LaunchAgents changed'):
        launchd.install(*OPT_IN, '--no-hooks')
    assert (launchd.config.read_bytes(), launchd.operations) == before


def test_mac_hub_preserves_loaded_job_when_bootout_fails(launchd):
    standalone(launchd)
    before = launchd.snapshot()
    launchd.fault = ('bootout', 'speaker')
    with pytest.raises(install_user.Problem, match='Restored the previous'):
        launchd.install(*OPT_IN, '--no-hooks')
    assert launchd.snapshot() == before


def test_mac_hub_restores_phone_when_reinstall_without_renderer_fails(launchd):
    launchd.install(*OPT_IN, '--no-hooks')
    before = launchd.snapshot()
    launchd.fault = ('bootstrap', 'relay')
    with pytest.raises(install_user.Problem):
        launchd.install(*OPT_IN, '--no-hooks', '--no-speaker')
    assert launchd.snapshot() == before


def test_mac_hub_reports_owned_job_that_cannot_unload(launchd):
    standalone(launchd)
    launchd.exit_wait = 20
    with pytest.raises(install_user.Problem, match='still loaded'):
        launchd.install(*OPT_IN, '--no-hooks')
    assert 'speaker' in launchd.loaded


def test_mac_hub_keeps_foreign_loaded_job_on_uninstall(launchd, capsys):
    launchd.install(*OPT_IN, '--no-hooks')
    launchd.loaded['hub'] = launchd.home / 'external.plist'
    launchd.install('--uninstall', '--no-hooks')
    assert launchd.path('hub').exists() and set(launchd.loaded) == {'hub'}
    assert 'current checkout does not own it' in capsys.readouterr().out


@pytest.mark.parametrize('form', ['phone', 'tablet'])
@pytest.mark.parametrize('url', [None, 'http://[::1]:3790', 'https://localhost:8443'])
def test_mac_hub_pairing_checks_reachable_https_before_issuing_credentials(tmp_path, monkeypatch, form, url):
    import phone_pair

    monkeypatch.setattr(sys, 'platform', 'darwin')
    monkeypatch.setattr(hub, 'os', SimpleNamespace(name='posix'))
    monkeypatch.setattr(Path, 'home', lambda: tmp_path)
    routing = SimpleNamespace(error='', host='', directory='hub', device='fixture-desktop',
                              settings=dict(hub_serve=True, hub_local_speaker=True, hub_url=url))
    # pairing reads this machine's saved settings; serve the fixture's instead of the checkout's
    monkeypatch.setattr(phone_pair, '_load_local_settings', lambda: routing.settings)
    monkeypatch.setattr(phone_pair, 'find_tailscale_cli', lambda: None)
    monkeypatch.setattr(phone_pair, 'enable_tailscale_https',
                        lambda *a, **k: pytest.fail('must not change Tailscale without a reachable plan'))
    args = SimpleNamespace(cmd='hub', action='pair', form=form)
    tty = [True]
    monkeypatch.setattr(sys.stdout, 'isatty', lambda: tty[0])
    monkeypatch.setattr(sys.stdin, 'isatty', lambda: tty[0])
    # A private terminal but no reachable HTTPS address (missing, loopback http or localhost):
    # refuse before any credential exists.
    with pytest.raises(ValueError, match='Tailscale|HTTPS'):
        hub.cli(args, routing)
    assert not (tmp_path / 'hub').exists()
    # A reachable HTTPS address, but output redirected: still nothing issued.
    routing.settings['hub_url'] = ORIGIN
    tty[0] = False
    with pytest.raises(ValueError, match='private terminal'):
        hub.cli(args, routing)
    assert not (tmp_path / 'hub').exists()
    # Both checks pass: the HTTPS address is accepted and the pairing is issued for it.
    tty[0] = True
    minted = []
    monkeypatch.setattr(phone_pair, 'mint_phone_pairing', lambda root, **kw: minted.append((root, kw)) or dict(
        name=kw['name'], link='hearwire://pair?fixture'))
    assert hub.cli(args, routing) == 0
    assert [(root, kw['hub_url'], kw['form']) for root, kw in minted] == [(tmp_path / 'hub', ORIGIN, form)]


@pytest.mark.parametrize('scenario', ['healthy', 'busy', 'no renderer', 'funnel', 'wrong address', 'unpublished', 'no address'])
def test_mac_hub_doctor_checks_launch_agents_and_phone_address(launchd, monkeypatch, scenario, capsys):
    import t3_remote

    url = {'wrong address': 'https://another.private.test:8443', 'no address': None}.get(scenario, ORIGIN)
    config = dict(hub_serve=True, hub_local_speaker=True, no_hooks=True, hub_url=url, phone_render=scenario != 'no renderer')
    for routing in (diagnostics.routing, hearwire.routing):
        monkeypatch.setattr(routing, 'settings', config)
        monkeypatch.setattr(routing, 'directory', '.hearwire')
        monkeypatch.setattr(routing, 'host', '')
    monkeypatch.setattr(hearwire, 'ROOT', launchd.checkout)
    calls = []

    def probe(argv, **_):
        calls.append(tuple(argv))
        if argv == ['tailscale', 'serve', 'status']:
            scope = 'Funnel on' if scenario == 'funnel' else 'tailnet only'
            if scenario == 'unpublished':
                return False, 'no command'
            return True, f'{ORIGIN} ({scope})\n|-- / proxy http://127.0.0.1:3790'
        assert argv[:2] == ['launchctl', 'print'], argv
        state = 'not running' if argv[2].endswith('-hub') and scenario == 'busy' else 'running'
        if argv[2].endswith('-relay') and scenario == 'busy':
            return True, '\tprogram = /elsewhere/python\n\tstate = running'
        return True, f'\tprogram = {install_user.PY}\n\tstate = {state}'

    def ffmpeg(*, path):
        assert path == install_user.MAC_HUB_PATH
        return None if scenario == 'busy' else '/opt/homebrew/bin/ffmpeg'

    monkeypatch.setattr(diagnostics, 'probe', probe)
    monkeypatch.setattr(diagnostics, 'hub_port_occupied', lambda: scenario == 'busy')
    monkeypatch.setattr(diagnostics, 'wake_report', lambda _: {})
    monkeypatch.setattr(diagnostics, 't3_send_json_status', lambda: None)
    monkeypatch.setattr(diagnostics, 'mac_tap_status', lambda *a, **kw: ('off', 'unknown', 'off'))
    monkeypatch.setattr(t3_remote, 'start_diagnostic', lambda: ('ok', 'fixture', ''))
    monkeypatch.setattr(hearwire, '_heartbeat_fresh', lambda: False)
    monkeypatch.setattr(phone, 'ffmpeg_path', ffmpeg)
    audio = {'name': 'fixture audio'}
    monkeypatch.setitem(sys.modules, 'sounddevice', SimpleNamespace(query_devices=lambda **kw: audio if kw else [audio]))
    checks = {check['id']: check for check in diagnostics.report(launchd.checkout, lambda: False,
                                                               launchd.checkout / 'off')['checks']}
    busy, render = scenario == 'busy', scenario != 'no renderer'
    assert checks['hub.service.hub']['status'] == ('fail' if busy else 'ok')
    assert checks['hub.service.follower']['status'] == ('fail' if busy else 'ok')
    assert checks['speaker.service']['status'] == 'ok'
    assert checks['hub.port']['status'] == ('fail' if busy else 'skip')
    assert checks['hub.service.phone']['status'] == ('ok' if render else 'skip')
    assert ('hub.ffmpeg' in checks) == render
    assert (('launchctl', 'print', launchd.domain + '/hearwire-phone') in calls) == render
    if render:
        assert checks['hub.ffmpeg']['status'] == ('fail' if busy else 'ok')
    assert checks['hub.tailscale']['status'] == ('fail' if scenario in ('funnel', 'unpublished') else 'ok')
    assert checks['hub.pair_url']['status'] == ('fail' if scenario in ('funnel', 'wrong address', 'no address') else 'ok')
    assert checks['hub.tailscale']['fix']['commands'] == [install_user.TAILSCALE_SERVE]
    if busy:
        hearwire.doctor()
        text = capsys.readouterr().out
        assert 'Another process is listening on 127.0.0.1:3790' in text
        assert 'Local hub follower LaunchAgent' in text
