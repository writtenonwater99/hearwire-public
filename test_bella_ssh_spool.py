"""Bound forward negotiation and interpreter-free admission in disposable spools."""
import json
import os
from pathlib import Path
import shutil
import subprocess
from types import SimpleNamespace

import pytest

import relay_client
import relay_writes
import ssh_spool


@pytest.fixture
def shell_spool(tmp_path):
    shell = (Path(os.environ['ProgramFiles']) / 'Git/usr/bin/sh.exe' if os.name == 'nt'
             else Path(shutil.which('sh') or '/bin/sh'))
    if not shell.is_file():
        pytest.skip('POSIX shell unavailable')
    tools = ('tail', 'cat', 'find', 'head', 'tr')
    # Hide both Python locations. On Windows, model the POSIX flock utility at
    # its fd boundary; the actual Windows store lock is exercised by ssh_python.
    setup = 'bin=${0%/*}; '
    for tool in tools:
        executable = f'"$bin/{tool}"' if os.name == 'nt' else f'command -p {tool}'
        setup += f'{tool}() {{ {executable} "$@"; }}; '
    if os.name == 'nt' or not shutil.which('flock'):
        lock = 'uname() { printf Linux; }; flock() { test "$*" = "-x 9" && printf x >&9; }; '
    else:
        lock = 'uname() { command -p uname -s; }; flock() { command -p flock "$@"; }; '

    def run(event, operation='forward', *, offer=None, locking=True, bound=True):
        command = ssh_spool.command('.', operation, 'sender', bound=bound, stamp=event.get('_spooled_at'))
        wire = json.dumps(event, ensure_ascii=False) + '\n'
        if operation == 'forward':
            wire = '\n' + wire + (json.dumps(offer) if offer else '') + '\n'
        script = setup + (lock if locking else '') + 'HOME=$PWD; PATH=/absent; ' + command
        return subprocess.run([str(shell), '-c', script, shell.as_posix()], cwd=tmp_path,
                              input=wire.encode(), capture_output=True, timeout=10)
    return run


def test_shell_only_direct_owner_and_partial_tail(tmp_path, shell_spool):
    (tmp_path / 'speaker').write_bytes(b'sender\n')
    path = tmp_path / 'events.jsonl'
    path.write_bytes(b'{"incomplete":true}')
    event = dict(hook_event_name='Stop', _reply_line='line', last_assistant_message='private')
    offer = dict(hook_event_name='PlaybackOffer', _reply_line='line')
    result = shell_spool(event, offer=offer)
    assert (result.returncode, result.stdout) == (0, b':local-offer'), result.stderr
    broken, complete = path.read_bytes().splitlines()
    assert broken.endswith(b'!') and json.loads(complete) == offer
    receipt = dict(hook_event_name='PlaybackComplete', line='line')
    assert shell_spool(receipt, 'receipt').returncode == 0
    assert path.read_bytes().splitlines() == [broken, complete, json.dumps(receipt).encode()]


@pytest.mark.parametrize('state', ['no-lock', 'old-follower', 'stale-follower', 'new-follower',
                                   'muted', 'policy', 'unready-policy', 'old-hub', 'registry'])
def test_shell_only_routing(tmp_path, shell_spool, state):
    root = tmp_path
    (root / 'speaker').write_text('other')
    (root / 'bound-followers-v1').mkdir()
    follower = root / 'bound-followers-v1' / 'other'
    if state not in ('old-follower', 'old-hub'):
        follower.touch()
    if state == 'stale-follower':
        os.utime(follower, (1, 1))
    if state in ('muted', 'old-hub'):
        (root / 'muted').touch()
    if state == 'policy':
        (root / 'policy-active').touch()
    if state in ('muted', 'policy'):
        (root / '.bound-hub-v1').touch()
    if state == 'unready-policy':
        (root / 'speech-policy.json').write_text('{}')
    if state == 'registry':
        (root / 'devices.json').write_text('[]')
    event = dict(version=1, text='fixture $HOME `date` \n café', _origin='sender', _spooled_at=123456.75)
    result = shell_spool(event, locking=state != 'no-lock')
    path = root / 'events.jsonl'
    if state in ('new-follower', 'muted', 'policy'):
        assert result.returncode == 0, result.stderr
        [record] = map(json.loads, path.read_bytes().splitlines())
        expected = {'muted': ('CaptionReply', 'muted'), 'policy': ('PolicyReply', 'policy'),
                    'new-follower': ('DesktopReply', 'other')}
        assert (record['hook_event_name'], record['to']) == expected[state]
        assert record['speech'] == event and record['_spooled_at'] == event['_spooled_at']
    else:
        assert result.returncode == 4, result.stderr
        assert result.stdout.decode() in ssh_spool.COMPATIBILITY_ERRORS
        assert not path.exists()


def test_shell_policy_report_and_legacy_notification(tmp_path, shell_spool):
    event = dict(hook_event_name='PolicyDevice', device='sender')
    path = tmp_path / 'events.jsonl'
    assert shell_spool(event, 'policy').returncode == 3 and not path.exists()
    policy = tmp_path / 'policy-active'
    policy.touch()
    assert shell_spool(event, 'policy').returncode == 0
    policy.unlink()
    notice = dict(hook_event_name='Notification', message='fixture')
    assert shell_spool(notice, bound=False).returncode == 3
    (tmp_path / 'speaker').write_text('other')
    assert shell_spool(notice, bound=False).returncode == 0
    assert list(map(json.loads, path.read_bytes().splitlines())) == [event, notice]


@pytest.mark.parametrize('operation', ['policy', 'receipt'])
def test_shell_report_diagnoses_missing_lock(shell_spool, monkeypatch, operation):
    event = dict(hook_event_name='PolicyDevice' if operation == 'policy' else 'PlaybackComplete')
    refused = shell_spool(event, operation, locking=False)
    calls = []
    def run(*args, **kwargs):
        calls.append(args)
        return refused
    monkeypatch.setattr(subprocess, 'run', run)
    with pytest.raises(ssh_spool.IncompatibleSpool, match='needs Python or POSIX flock'):
        ssh_spool.send_report(['ssh', 'fixture'], '.', operation, json.dumps(event).encode(), 2)
    assert len(calls) == 1


def test_new_sender_never_tries_legacy_forward_on_an_old_broker(monkeypatch):
    calls = []
    def old_broker(argv, **kwargs):
        calls.append(argv[-1])
        assert argv[-1] != 'hearwire-relay-v1 forward', 'legacy dispatch would enqueue unbound speech'
        return subprocess.CompletedProcess(argv, 1, b'', b'{"error":"request rejected"}')
    monkeypatch.setattr(subprocess, 'run', old_broker)
    messages = []
    assert relay_client.reserve_speech(SimpleNamespace(host='fixture', settings={}), 'sender',
                                       dict(version=1, text='fixture'), '', messages.append)
    assert calls == ['hearwire-relay-v1 forward-bound'] and 'forward-bound' in messages[0]


@pytest.mark.parametrize('transport', ['app', 'ssh'])
def test_old_indicators_do_not_authorize_bound_records(tmp_path, transport):
    (tmp_path / 'devices.json').write_text(json.dumps([dict(id='other', transport=transport)]))
    (tmp_path / 'speaker').write_text('other')
    (tmp_path / 'wake-monitor').touch()
    (tmp_path / 'seen').mkdir()
    (tmp_path / 'seen' / 'other').touch()
    with pytest.raises(ssh_spool.IncompatibleSpool, match='upgrade'):
        relay_writes.dispatch(tmp_path, 'sender', 'forward', dict(session=None, event=dict(version=1, text='fixture')))
    assert not (tmp_path / 'events.jsonl').exists()
