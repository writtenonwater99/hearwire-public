#!/usr/bin/env python3
'''Run the Mac hub and its workers with captured audio in a disposable profile.

Run with the checkout's venv. Supply pre-downloaded Kokoro assets from a
separate directory with --models to measure real synthesis.
'''
import argparse
from collections import Counter
from contextlib import ExitStack, closing, suppress
import hashlib
import http.client
import json
import os
from pathlib import Path
import runpy
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1]
DESKTOP, PEER, APP = 'probe-mac', 'probe-peer', 'probe-phone'
OWN = 'The local build passed.'
FORWARDED = 'The remote build passed.'
PHONE = 'The phone clip is ready.'


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def seed(checkout, root):
    import hub_store as store
    from hook.file_wake import open_watch

    config = dict(hub_serve=True, hub_local_speaker=True, phone_render=True, device=DESKTOP,
                  no_hooks=True, t3_watch='off', summary='off', engine='kokoro', switch_cue=False, switch_name=False)
    (checkout / 'config.local.json').write_text(json.dumps(config), encoding='utf-8')
    store.initialize(root)
    with store.locked(root):
        store.register(root, DESKTOP, 'Fixture desktop', 'macos', 'desktop', 'local')
        store.register(root, PEER, 'Fixture peer', 'linux', 'desktop', 'ssh')
        store.register(root, APP, 'Fixture phone', 'ios', 'phone', 'app')
        store.write(root / 'tokens.json', json.dumps({sys.stdin.read(): {'device': APP}}), private=True)
    store.change(root, 'switch', DESKTOP)
    (root / '.sessions-sweep').touch()
    with ExitStack() as lifetime:
        require(open_watch((root / 'events.jsonl',), lifetime, files=True) is not None,
                'Could not open a kqueue event-file watch')


def instrument(checkout, desktop):
    if desktop:
        from _install_matrix_child import capture_output

        capture_output()
    import speaker

    if desktop:
        speaker.Ducker = lambda *_: SimpleNamespace(hold=lambda: None, release=lambda **_: None,
                                                     retry_repair=lambda: None)
        speaker.Speaker._default_out_id = lambda self: None
    if os.environ['PROOF_FIXTURE_PCM'] == '1':
        def load(self):
            self.engine = 'kokoro'

        def synthesize(self, text):
            t = self.np.arange(speaker.SR) / speaker.SR
            self._render_voice = self.c['voice']
            yield (0.12 * self.np.sin(2 * self.np.pi * 440 * t)).astype(self.np.float32)

        speaker.Speaker._load_kokoro = load
        speaker.Speaker._synth_stream = synthesize
    audit = checkout / ('speaker-synthesis' if desktop else 'phone-synthesis')
    synth = speaker.Speaker._synth_piece

    def record(self, text, *args, **kwargs):
        with audit.open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(text) + '\n')
        yield from synth(self, text, *args, **kwargs)

    speaker.Speaker._synth_piece = record
    return speaker


def child(action, args):
    checkout, home = Path.cwd(), Path.home()
    require(home.parent == checkout.parent and home.name == 'home' and checkout.name == 'Hearwire café',
            'Expected a throwaway home beside the checkout')
    sys.path.insert(0, str(checkout))
    os.umask(0o077)
    root = home / '.hearwire'
    if action == 'seed':
        return seed(checkout, root)
    if action in ('forward', 'select-phone'):
        import hub_retention
        import hub_store as store

        with store.locked(root):
            if action == 'select-phone':
                # Seed the selection without queuing the switch announcement.
                store.write(root / 'speaker', APP)
                return None
            hub_retention.rotate_events(root / 'events.jsonl')
            store.append_event(root, dict(hook_event_name='Stop', _origin=PEER, session_id='wire-peer',
                                          last_assistant_message=FORWARDED), already_locked=True)
        return None
    if action == 'speaker.py':
        return instrument(checkout, True).main([action, *args])
    if action == 'phone.py':
        instrument(checkout, False)
    require(action in ('hearwire.py', 'hook/speak.py', 'hook/remote_relay.py', 'phone.py'),
            'Unsupported foreground proof entry point')
    target = checkout / action
    sys.argv = [str(target), *args]
    sys.path.insert(0, str(target.parent))
    runpy.run_path(str(target), run_name='__main__')


def counts(path):
    try:
        return Counter(map(json.loads, path.read_text(encoding='utf-8').splitlines()))
    except (FileNotFoundError, json.JSONDecodeError):
        return Counter()


def request(port, token=None, path='/v1/state'):
    try:
        with closing(http.client.HTTPConnection('127.0.0.1', port, timeout=1)) as connection:
            headers = {'Authorization': 'Bearer ' + token} if token else {}
            connection.request('GET', path, headers=headers)
            response = connection.getresponse()
            response.read()
            return response.status
    except (OSError, http.client.HTTPException):
        return None


def stop(processes):
    for process, _ in reversed(processes):
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
    for process, _ in reversed(processes):
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=5)


def prove(work, ffmpeg, models):
    home, checkout, state, temp = (work / name for name in ('home', 'Hearwire café', 'state', 'tmp'))
    for folder in (home, checkout, state, temp):
        folder.mkdir(mode=0o700)
    for path in SOURCE.glob('*.py'):
        if not path.name.startswith('test_') and path.name != 'conftest.py':
            shutil.copyfile(path, checkout / path.name)
    for folder in ('hook', 'locales', 'agent_adapters'):
        shutil.copytree(SOURCE / folder, checkout / folder,
                        ignore=shutil.ignore_patterns('.*', 'test_*', '__pycache__'))
    (checkout / 'voices').mkdir()
    for name in ('config.json', 'voices/catalog.json'):
        shutil.copyfile(SOURCE / name, checkout / name)
    shutil.copyfile(SOURCE / 'scripts/_install_matrix_child.py', checkout / '_install_matrix_child.py')
    if models:
        (checkout / 'models').mkdir()
        for name in ('kokoro-v1.0.onnx', 'voices-v1.0.bin'):
            shutil.copyfile(models / name, checkout / 'models' / name)
    encoder = home / '.local/bin/ffmpeg'
    encoder.parent.mkdir(parents=True)
    shutil.copyfile(ffmpeg, encoder)
    encoder.chmod(0o700)
    root = home / '.hearwire'
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    env = dict(HOME=str(home), PATH='/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin',
               LC_ALL='en_US.UTF-8', TMPDIR=str(temp), HF_HUB_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1',
               PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1', PROOF_FIXTURE_PCM='0' if models else '1',
               HW_MATRIX_CHECKOUT=str(checkout), HW_MATRIX_STATE=str(state))
    processes = []
    command = [sys.executable, '-I', '-B', str(Path(__file__).resolve()), '--child']

    def run(*words, data=None):
        result = subprocess.run([*command, *words], cwd=checkout, env=env, input=data,
                                capture_output=True, encoding='utf-8', timeout=20)
        require(result.returncode == 0 and not (result.stdout or result.stderr),
                f'{words[0]} did not exit quietly ({result.returncode}): {result.stderr}')

    def start(*words):
        log = state / (Path(words[0]).stem + '.log')
        with log.open('wb') as stream:
            process = subprocess.Popen([*command, *words], cwd=checkout, env=env, stdin=subprocess.DEVNULL,
                                       stdout=stream, stderr=stream, start_new_session=True)
        processes.append((process, log))
        return process

    def until(observe, label):
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            for process, log in processes:
                if process.poll() is not None:
                    raise RuntimeError(f'{log.name} exited: {log.read_text()[-2000:]}')
            if value := observe():
                return value
            time.sleep(0.05)
        logs = {log.name: log.read_text(errors='replace')[-1000:] for _, log in processes}
        raise RuntimeError(f'Timed out waiting for {label}: {logs}')

    def hook(text, session):
        run('hook/speak.py', data=json.dumps(dict(hook_event_name='Stop', session_id=session,
                                                 last_assistant_message=text)))

    audit, capture = checkout / 'speaker-synthesis', state / 'audio.f32'
    token = secrets.token_urlsafe(32)
    run('seed', data=hashlib.sha256(token.encode()).hexdigest())
    print('kqueue opened the event-file watch')
    try:
        start('hearwire.py', 'hub', 'serve', '--port', str(port))
        until(lambda: request(port) == 401, 'unauthenticated API rejection')
        require(request(port, token) == 200, 'Synthetic phone authorization failed')
        print('API returned 401 without a key and 200 for the synthetic phone')
        speaker = start('speaker.py', 'run')
        start('hook/remote_relay.py')
        until(lambda: (checkout / 'relay-heartbeat').exists() and (checkout / 'speaker.pid').exists(), 'worker startup')
        hook(OWN, 'wire-local')
        log = checkout / 'hearwire-speaker.log'
        until(lambda: log.exists() and b'spoke ' in log.read_bytes(), 'local playback completion')
        first = capture.stat().st_size
        run('forward')
        until(lambda: counts(audit)[FORWARDED] and capture.stat().st_size > first, 'follower audio after rotation')
        run('select-phone')
        hook(PHONE, 'wire-phone')
        admission = until(lambda: next((root / 'render').glob('*.json'), None), 'phone admission')
        render_request = json.loads(admission.read_bytes())
        require(render_request['device'] == APP and render_request['event']['last_assistant_message'] == PHONE,
                'The render request did not address the hook reply to the phone')
        renderer = start('phone.py')
        clip = root / 'audio' / (render_request['id'] + '-p0.m4a')
        until(clip.exists, 'first phone clip')
        audio_path = '/v1/audio/' + clip.name
        until(lambda: request(port, token, audio_path) == 200, 'authenticated phone clip')
        require(request(port, path=audio_path) == 401, 'The phone clip was available without credentials')
        subprocess.run([str(encoder), '-nostdin', '-v', 'error', '-i', str(clip), '-f', 'null', '-'],
                       env=env, check=True, timeout=15)
        time.sleep(0.8)  # Allow duplicate work on either route to surface.
        require(counts(audit) == Counter({OWN: 1, FORWARDED: 1}), 'Desktop synthesis count differs')
        phone_counts = counts(checkout / 'phone-synthesis')
        require(phone_counts == Counter({PHONE: 1}), f'Phone synthesis count differs: {phone_counts}')
        for path, mode in ((root, 0o700), (root / 'tokens.json', 0o600), (root / 'events.jsonl', 0o600), (clip, 0o600)):
            require(path.stat().st_mode & 0o777 == mode, f'{path.name} was not owner-only')
        print('Local hook synthesized once; forwarded reply synthesized once after event-file rotation')
        print(f'Synthetic phone fetched one playable AAC clip ({clip.stat().st_size} bytes)')
        print('Hub directory and credential, event and clip files were owner-only')
        if models:
            for name, process in (('Speaker', speaker), ('Renderer', renderer)):
                rss = subprocess.check_output(['/bin/ps', '-o', 'rss=', '-p', str(process.pid)], text=True, env=env)
                print(f'{name} RSS: {int(rss.strip())} KiB')
            admitted_ns = int(admission.name.split('-', 1)[0])
            print(f'Cold admission to first clip: {(clip.stat().st_mtime_ns - admitted_ns) / 1e9:.3f} s')
        else:
            print('Real voice RSS and cold clip latency skipped: no model directory supplied')
    finally:
        stop(processes)
    print('All four foreground processes stopped')


def main():
    if sys.argv[1:2] == ['--child']:
        return child(sys.argv[2], sys.argv[3:])
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scratch', type=Path, required=True, help='parent of the throwaway profile')
    parser.add_argument('--ffmpeg', type=Path, required=True, help='local executable to copy into the profile')
    parser.add_argument('--models', type=Path, help='pre-downloaded Kokoro assets outside any live install')
    args = parser.parse_args()
    require(sys.platform == 'darwin', 'Run this foreground proof on macOS')
    with tempfile.TemporaryDirectory(prefix='hub-proof-', dir=args.scratch) as work:
        prove(Path(work), args.ffmpeg, args.models)


if __name__ == '__main__':
    sys.exit(main())
