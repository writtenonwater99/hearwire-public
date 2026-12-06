"""Native Windows contracts that a scheduler fake cannot exercise."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import StringIO
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest

import hub
import hub_retention
import hub_store as store
import install_user
import windows_acl
from hook import file_wake, routing


pytestmark = pytest.mark.skipif(sys.platform != 'win32', reason='Native Windows hub filesystem and socket behavior')
CHECKOUT = Path(__file__).resolve().parents[1]


@pytest.fixture
def home(tmp_path, monkeypatch):
    home = tmp_path / 'profile'
    home.mkdir()
    monkeypatch.setenv('HOME', str(home))
    monkeypatch.setenv('USERPROFILE', str(home))
    monkeypatch.setenv('APPDATA', str(home / 'Roaming'))
    monkeypatch.setenv('LOCALAPPDATA', str(home / 'Local'))
    return home


def test_hub_state_pairing_and_successor_files_have_private_acls(home, monkeypatch):
    root = home / 'Voices café' / 'Hub state'
    root.mkdir(parents=True, mode=0o777)
    (root / 'existing').write_bytes(b'standalone state')
    old = {path: windows_acl.descriptor(path) for path in (root, root / 'existing')}
    install_user.windows_hub_state(root)
    assert {path: windows_acl.descriptor(path) for path in old} == old
    install_user.windows_hub_state(root, prepare=True)
    store.require_private_windows_root(root)
    cfg = dict(hub_serve=True, hub_local_speaker=True, hub_url='https://fixture.example.ts.net:8443')
    options = SimpleNamespace(error='', host='', settings=cfg, directory=str(root.relative_to(home)))
    for name, value in vars(options).items():
        monkeypatch.setattr(routing, name, value)

    # Simulate a folder left by a runtime that relied on Python's mkdir mode.
    plain = root / 'audio'
    plain.mkdir(mode=0o700)
    (plain / 'prior.m4a').write_bytes(b'prior clip')
    args = SimpleNamespace(cmd='hub', action='pair', form='phone', name='Fixture phone', show_token=True)
    class Terminal(StringIO):
        def isatty(self):
            return True

    # A fixture token in a private in-memory terminal never leaves this test.
    with monkeypatch.context() as terminal:
        terminal.setattr(sys, 'stdout', Terminal())
        terminal.setattr(sys, 'stderr', StringIO())
        terminal.setitem(sys.modules, 'qrcode', None)
        assert hub.cli(args, options) == 0
        with pytest.raises(ValueError, match='Choose another pairing name'):
            hub.cli(SimpleNamespace(**(vars(args) | {'name': 'NUL'})), options)
    [token] = store.token_registry(root / 'tokens.json').values()
    assert token['device'] == 'fixture-phone'
    event_file = root / 'events.jsonl'
    with store.locked(root):
        hub_retention.rotate_events(event_file)
    store.write(root / 'render' / 'render-job', 'payload')
    exercise_spool_writers(root, monkeypatch)
    for folder in ('audio', 'clients', 'seen', 'render', 'catalogs', 'replies', 'thread-registry',
                   'rich', 'relay-ready', 'relay-completions', 'voice-preferences', 'local-seen', 'models/wake'):
        assert (root / folder).is_dir(), folder
    for path in root.rglob('*'):
        assert windows_acl.check_path(path, inherited_ok=True), path
    assert (plain / 'prior.m4a').read_bytes() == b'prior clip'
    assert (root / 'existing').read_bytes() == b'standalone state'


def exercise_spool_writers(root, monkeypatch):
    import inbox_relay
    import phone
    import relay_writes
    import rich_cards
    import voices
    import wake
    from hook import speak

    for folder in ('catalogs', 'replies', 'relay-ready', 'relay-completions'):
        store.write(relay_writes.child(root, folder, 'fixture.json'), '{}')
    inbox_relay.write_local(root, 'fixture-pc', b'{}')
    with rich_cards.Cards(root, lambda *args: None).transaction() as db:
        assert db.execute('SELECT 1').fetchone()[0] == 1
    voices.VoiceLibrary(root).select('default', agent='claude', allow_download=False)
    assert wake.save_grant(root, True, expected=wake.request_grant(root))

    def render_hook(argv, *, env, **options):
        assert argv == [sys.executable, str(phone.remote_relay.routing.ROOT / 'hearwire.py'), 'event'], argv
        work = Path(env['HEARWIRE_DIR'])
        assert windows_acl.check_path(work, inherited_ok=True), work
        spool = work / 'spool'
        speak.private_dir(str(spool))
        job = spool / 'fixture.json'
        job.write_text(json.dumps(dict(line_id='fixture', text='A test reply.')), encoding='utf8')
        for path in (spool, job):
            assert windows_acl.check_path(path, inherited_ok=True), path

    with monkeypatch.context() as renderer:
        renderer.setattr(speak, 'routing', routing)
        renderer.setattr(phone, 'renderer_run', render_hook)
        assert list(phone.jobs_for(dict(version=1, text='A test reply.'), 'fixture', render_dir=root / 'render')) == [
            ([dict(line_id='fixture', text='A test reply.')], True)
        ]
    assert not list((root / 'render').glob('phone-*'))


def test_event_append_refuses_existing_broad_file_acl(home, monkeypatch):
    root = home / 'hub'
    windows_acl.create_private_directory(root)
    monkeypatch.setattr(routing, 'settings', dict(hub_serve=True, hub_local_speaker=True))
    monkeypatch.setattr(routing, 'directory', 'hub')
    monkeypatch.setattr(routing, 'host', '')
    monkeypatch.setattr(routing, 'error', '')
    path = root / 'events.jsonl'
    store.append_event(root, {'text': 'first fixture'})
    before = path.read_bytes()
    subprocess.run(['icacls.exe', str(path), '/grant', '*S-1-5-11:R'],
                   capture_output=True, check=True, timeout=10)
    assert windows_acl.check_path(root, inherited_ok=True)
    assert not windows_acl.check_path(path, inherited_ok=True)
    with pytest.raises(PermissionError, match='event spool ACL'):
        store.append_event(root, {'text': 'second fixture'})
    assert path.read_bytes() == before


def test_store_lock_excludes_another_process(home):
    root = home / 'hub'
    windows_acl.create_private_directory(root)
    code = '''import msvcrt, sys
from pathlib import Path
root = Path(sys.argv[1])
with (root / '.lock').open('a+b') as file:
    file.seek(0)
    try:
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        print('locked')
    else:
        print('acquired')
'''

    def try_lock():
        return subprocess.run([sys.executable, '-I', '-B', '-c', code, str(root)], cwd=home,
                              capture_output=True, text=True, timeout=20, check=True).stdout.strip()

    with store.locked(root):
        assert try_lock() == 'locked'
    assert try_lock() == 'acquired'


def test_rotation_drains_open_readers_and_publishes_new_events(home):
    root = home / 'hub'
    windows_acl.create_private_directory(root)
    store.initialize(root)
    path = root / 'events.jsonl'
    store.append_event(root, {'text': 'before'})
    with hub_retention.open_tail(path) as api, hub_retention.open_tail(path) as follower:
        original = path.stat()
        with store.locked(root):
            hub_retention.rotate_events(path)
            store.append_event(root, {'text': 'after'}, already_locked=True)
        assert not os.path.samestat(original, path.stat())
        assert json.loads(api.readline())['text'] == 'before'
        assert json.loads(follower.readline())['text'] == 'before'
        assert api.read() == follower.read() == b''
        assert json.loads(path.read_bytes())['text'] == 'after'
    assert not list(root.glob('.events-retired-*'))


def test_native_notification_wakes_the_event_tail(home, monkeypatch):
    path = home / 'events.jsonl'
    path.touch()
    real_watch = file_wake.open_watch
    waiting = threading.Event()

    def watch(paths, lifetime, *, files):
        native_wait = real_watch(paths, lifetime, files=files)
        assert native_wait is not None

        def wait(_):
            waiting.set()
            native_wait(8)

        return wait

    monkeypatch.setattr(file_wake, 'open_watch', watch)
    stop = threading.Event()
    with closing(hub.follow(path, stop)) as tail, ThreadPoolExecutor(max_workers=1) as pool:
        assert next(tail) is None and next(tail) is None
        # The parent-directory watcher can wake when the writer creates .lock.
        pending = pool.submit(next, (record for record in tail if record is not None))
        try:
            assert waiting.wait(5)
            store.append_event(home, {'text': 'native wake'})
            assert json.loads(pending.result(timeout=5))['text'] == 'native wake'
        finally:
            stop.set()


def test_load_uses_a_home_relative_windows_directory(home):
    directory = str(Path('Voices café') / 'Hub state')
    config = home / 'config.json'
    config.write_text(json.dumps(dict(hub_serve=True, hub_local_speaker=True, hub_directory=directory)), encoding='utf-8')
    _, _, _, loaded, error = routing.load(config, env={})
    assert not error and loaded == directory
    root = home / loaded
    install_user.windows_hub_state(root, prepare=True)
    assert root.is_dir() and windows_acl.check_path(root)
    assert routing.check('ssh-host', directory=directory, windows_local=True)
    for unsafe in ('C:/absolute', 'C:relative', '../escape', '//server/share', '/root', 'any/NUL.txt',
                   'file:stream', '.', 'name.', 'space '):
        assert routing.check(directory=unsafe, windows_local=True), unsafe


def test_hub_loopback_bind_is_exclusive():
    with hub.HubServer(('127.0.0.1', 0), hub.Handler, exclusive_address=True) as server:
        assert server.server_address[0] == '127.0.0.1'
        with socket.socket() as competitor:
            competitor.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with pytest.raises(OSError):
                competitor.bind(server.server_address)
