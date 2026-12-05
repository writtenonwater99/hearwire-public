'''Compare existing roles with the same installer and doctor fixtures at the base revision.'''
import ctypes.util
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

from test_install_shell_roles import bootstrap  # noqa: F401

import pytest
import diagnostics
import hearwire
import hub_store
import install_user
import phone
import t3_remote

REPO = Path(__file__).resolve().parent
BASE = '74773079'
CURRENT = install_user, diagnostics, hearwire


@pytest.fixture(scope='module')
def base_source(tmp_path_factory):
    root = tmp_path_factory.mktemp('role-base')
    env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM='1', GIT_TERMINAL_PROMPT='0')
    for name in ('install_user.py', 'diagnostics.py', 'hearwire.py', 'install.sh'):
        data = subprocess.check_output(['git', '-C', str(REPO), 'show', f'{BASE}:{name}'], env=env, timeout=20)
        (root / name).write_bytes(data)
    return root


def load_base(root, patch):
    patch.setattr(sys, 'path', sys.path[:])
    modules = []
    for name in ('install_user', 'diagnostics', 'hearwire'):
        spec = importlib.util.spec_from_file_location('_base_' + name, root / (name + '.py'))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        modules.append(module)
    modules[1].installer = modules[0]
    return modules


def role_run(modules, platform, role, flags, work, patch, capture):
    installer, doctor, cli = modules
    home, checkout = work / 'home', work / 'checkout'
    home.mkdir(parents=True)
    checkout.mkdir()
    (home / '.claude').mkdir()
    (home / '.codex').mkdir()
    config = checkout / 'config.local.json'
    config.write_text(json.dumps(dict(device='fixture-desktop', machine='fixture-machine',
                                      **({'bgfx': True} if role == 'tap' else {}))), encoding='utf-8')
    patch.setattr(sys, 'platform', platform)
    if not hasattr(os, 'getuid'):
        patch.setattr(os, 'getuid', lambda: 501, raising=False)
    patch.setattr(Path, 'home', lambda: home)
    patch.setenv('HOME', str(home))
    patch.setenv('CLAUDE_CONFIG_DIR', str(home / '.claude'))
    patch.setenv('CODEX_HOME', str(home / '.codex'))
    patch.setenv('HEARWIRE_TAP_SIGN', '-')
    patch.setenv('HEARWIRE_BACKUP_DIR', str(work / 'backups'))
    patch.setattr(installer, 'time', SimpleNamespace(**{**vars(installer.time), 'time_ns': lambda: 1_234_567_890}))
    patch.setattr(hub_store, 'iso', lambda _: '2000-01-01T00:00:00+00:00')
    patch.setattr(installer, 'ROOT', checkout)
    patch.setattr(installer, 'PY', str(checkout / '.venv/bin/python'))
    patch.setattr(installer, 'WINDOWS', False)
    patch.setattr(installer, 'preflight', lambda: None)
    patch.setattr(installer, 'models', lambda: None)
    patch.setattr(installer, 'install_voice_assets', lambda _: None)
    patch.setattr(cli, 'ROOT', checkout)
    patch.setattr(cli, '_heartbeat_fresh', lambda: False)
    patch.setattr(cli, '_privacy_roots', lambda: [checkout])
    patch.setattr(shutil, 'which', lambda name: None)
    patch.setattr(installer, 'systemd_session', lambda: role != 'detached')
    patch.setattr(ctypes.util, 'find_library', lambda _: 'portaudio')
    patch.setattr(doctor, 'wake_report', lambda _: {})
    patch.setattr(doctor, 't3_send_json_status', lambda: None)
    patch.setattr(doctor, 'hub_port_occupied', lambda: False)
    patch.setattr(phone, 'ffmpeg_path', lambda: '/fixture/ffmpeg')
    patch.setattr(t3_remote, 'start_diagnostic', lambda: ('ok', 'fixture', ''))
    audio = {'name': 'Fixture output'}
    patch.setitem(sys.modules, 'sounddevice', SimpleNamespace(query_devices=lambda **kw: audio if kw else [audio]))
    active, enabled, calls = set(), set(), []

    def run(argv, **kw):
        calls.append(tuple(argv))
        exe = argv[0]
        status = 0
        output = ''
        if exe == 'systemctl':
            _, _, op, *rest = argv
            unit = rest[-1] if rest else ''
            if op == 'is-active':
                output = 'active' if unit in active else 'inactive'
            elif op == 'is-enabled':
                output = 'enabled' if unit in enabled else ('disabled' if installer.unit_path(unit.removeprefix(
                    'hearwire-').removesuffix('.service')).exists() else 'not-found')
            elif op == 'enable':
                enabled.add(unit)
            elif op == 'restart':
                active.add(unit)
            elif op in ('stop', 'disable'):
                active.discard(unit)
                if op == 'disable':
                    enabled.discard(unit)
            else:
                assert op == 'daemon-reload', argv
        elif exe == 'launchctl':
            if argv[1] == 'bootstrap':
                active.add(Path(argv[-1]).stem)
            else:
                assert argv[1] == 'bootout', argv
                active.discard(argv[-1].split('/')[-1])
        elif exe == 'bash':
            assert argv[1:] == [str(checkout / 'tools/mac-tap/build.sh'), 'install']
            plist, _, link, binary = installer.tap_paths(home, checkout)
            binary.parent.mkdir(parents=True)
            binary.write_bytes(b'fixture tap')
            if os.name == 'posix':
                link.parent.mkdir(parents=True)
                link.symlink_to(binary)
            installer.write_tap_agent(plist, checkout, binary)
            active.add('hearwire-tap')
        elif exe == 'xcrun':
            assert role == 'tap'
        else:
            assert exe == installer.PY and argv[-1] in ('test', 'start'), argv
        return subprocess.CompletedProcess(argv, status, stdout=output, stderr='')

    def probe(argv, **_):
        calls.append(tuple(argv))
        if argv[:2] == ['launchctl', 'print']:
            return argv[-1].split('/')[-1] in active, 'fixture launchd'
        if argv[0] == 'systemctl':
            return argv[-1] + '.service' in active, 'fixture systemd'
        if argv == ['tailscale', 'serve', 'status']:
            return True, 'https://fixture.test:8443 (tailnet only)\n|-- / proxy http://127.0.0.1:3790'
        if Path(argv[0]).name == 'hearwire-tap':
            return True, '{"state":"live","permission":"granted","detail":"fixture tap"}'
        assert argv[0] == 'ssh', argv
        return False, 'Connection refused'

    patch.setattr(subprocess, 'run', run)
    patch.setattr(doctor, 'probe', probe)

    def invoke(*args):
        patch.setattr(sys, 'argv', ['install_user.py', *args])
        error = None
        try:
            installer.main()
        except installer.Problem as exc:
            error = str(exc)
        output = capture.readouterr()
        return error, output.out, output.err

    def files():
        names = {'config.local.json', 'devices.json', 'speaker', 'muted', 'settings.json', 'hooks.json',
                 'CLAUDE.md', 'AGENTS.md', 'hearwire-tap'}
        return {str(path.relative_to(work)): path.read_bytes() for path in work.rglob('*') if path.is_file()
                and (path.name in names or path.suffix in ('.service', '.plist'))}

    before = files()
    preflight, dry = invoke(*flags, '--check-options'), invoke(*flags, '--dry-run')
    assert files() == before and not active
    result = invoke(*flags)
    installed = files(), active.copy(), enabled.copy()
    settings, host, device, directory, error = installer.routing.load(config, env={})
    identity = host, device, directory, error, installer.routing.local_identity(settings, device)
    for key, value in dict(settings=settings, host=host, device=device, directory=directory, error=error).items():
        for target in (doctor.routing, cli.routing):
            patch.setattr(target, key, value)
    report = doctor.report(checkout, lambda: False, checkout / 'off')
    with patch.context() as imports:
        imports.setitem(sys.modules, 'diagnostics', doctor)
        code = cli.doctor()
    plain = capture.readouterr()
    uninstall = invoke('--uninstall', *(('--wsl',) if role == 'wsl-hooks' else ()))
    return dict(preflight=preflight, dry_run=dry, install=result, installed=installed, identity=identity,
                doctor_json=report, doctor_plain=(code, plain), uninstall=uninstall, remaining=files(),
                active=active, enabled=enabled, commands=calls)


@pytest.mark.parametrize('platform,role,flags', [
    ('darwin', 'standalone', ()),
    ('darwin', 'member', ('--hub', 'peer.test')),
    ('darwin', 'agent-only', ('--no-speaker', '--hub', 'peer.test')),
    ('darwin', 'tap', ()),
    ('darwin', 'headless-refused', ('--hub-serve',)),
    ('linux', 'standalone', ()),
    ('linux', 'detached', ()),
    ('linux', 'member', ('--hub', 'peer.test')),
    ('linux', 'agent-only', ('--no-speaker', '--hub', 'peer.test')),
    ('linux', 'headless', ('--hub-serve',)),
    ('linux', 'headless-api', ('--hub-serve', '--no-speaker')),
    ('linux', 'combined', ('--hub-serve', '--hub-speaker')),
    ('linux', 'combined-api', ('--hub-serve', '--hub-speaker', '--no-speaker')),
    ('linux', 'wsl-hooks', ('--wsl',)),
])
def test_existing_role_matches_base(platform, role, flags, base_source, tmp_path, monkeypatch, capsys):
    work = tmp_path / 'profile'
    with monkeypatch.context() as patch:
        base = role_run(load_base(base_source, patch), platform, role, flags, work, patch, capsys)
    shutil.rmtree(work)
    with monkeypatch.context() as patch:
        current = role_run(CURRENT, platform, role, flags, work, patch, capsys)
    assert current == base
    assert bool(current['install'][0]) == (role == 'headless-refused')
    assert current['uninstall'][0] is None


@pytest.mark.parametrize('kernel,flags', [
    ('Darwin', ()),
    ('Darwin', ('--hub', 'peer.test')),
    ('Darwin', ('--hub-serve',)),
    ('Linux', ()),
    ('Linux', ('--hub-serve',)),
    ('Linux', ('--hub-serve', '--hub-speaker')),
    ('Linux', ('--hub-serve', '--no-speaker')),
    ('Linux', ('--hub', 'peer.test', '--no-speaker')),
    ('Linux', ('--uninstall',)),
])
def test_existing_shell_decisions_match_base(bootstrap, base_source, kernel, flags):
    current = bootstrap('--dry-run', *flags, kernel=kernel)
    base = bootstrap('--dry-run', *flags, kernel=kernel, source=base_source / 'install.sh')
    assert (current.returncode, current.stdout, current.stderr) == (base.returncode, base.stdout, base.stderr)
