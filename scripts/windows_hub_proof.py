"""Prove the native Windows hub and speaker with an isolated, foreground fixture.

Run from the checkout with .venv/Scripts/python.exe -B scripts/windows_hub_proof.py.
Use --voice-model to copy and load already installed Kokoro models.
"""
import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import http.client
import json
import multiprocessing
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1]
DEVICE = 'proof-pc'
OTHER = 'proof-origin'
DIRECT = 'The local build passed.'
FORWARDED = 'A different machine sent this report.'
DIRECTORY = 'Hub state'


# Loaded in every Python child, including the follower's hook subprocess.
SITE_GUARD = '''import os, sys
from pathlib import Path

def guard(event, args):
    if event == 'socket.connect' and args[1][0] != '127.0.0.1':
        raise PermissionError('Proof allows only IPv4 loopback connections')
    if event == 'socket.getaddrinfo' and args[0] not in (None, '127.0.0.1'):
        raise PermissionError('Proof does not resolve network names')
    if event == 'subprocess.Popen':
        exe, command = args[:2]
        if exe is None:
            quote = chr(34)
            exe = command.split(quote, 2)[1] if command.startswith(quote) else command.split(maxsplit=1)[0]
        if Path(os.fsdecode(exe)).name.lower() != 'python.exe':
            raise PermissionError('Proof allows only Python child processes')

try:
    if Path.home() != Path(os.environ['USERPROFILE']) or Path.cwd() != Path(os.environ['HW_MATRIX_CHECKOUT']):
        raise RuntimeError('Proof child needs its isolated Windows profile and checkout')
    sys.addaudithook(guard)
except BaseException:
    os._exit(125)
'''


def stage(base, voice_model):
    checkout = base / 'checkout'
    checkout.mkdir()
    for file in SOURCE.glob('*.py'):
        if not file.name.startswith('test_') and file.name != 'conftest.py':
            shutil.copyfile(file, checkout / file.name)
    ignore = shutil.ignore_patterns('__pycache__', 'test_*', 'portrait_assets', 'release')
    for folder in ('hook', 'locales', 'desktop', 'agent_adapters'):
        shutil.copytree(SOURCE / folder, checkout / folder, ignore=ignore)
    shutil.copyfile(SOURCE / 'config.json', checkout / 'config.json')
    shutil.copyfile(SOURCE / 'scripts/_install_matrix_child.py', checkout / 'capture_harness.py')
    if voice_model:
        models = checkout / 'models'
        models.mkdir()
        for name in ('kokoro-v1.0.onnx', 'voices-v1.0.bin'):
            shutil.copyfile(SOURCE / 'models' / name, models / name)
    config = dict(hub_serve=True, hub_local_speaker=True, phone_render=False, device=DEVICE,
                  hub_directory=DIRECTORY, no_hooks=True, summary='off', engine='kokoro', voice='af_bella')
    (checkout / 'config.local.json').write_text(json.dumps(config), encoding='utf-8')
    return checkout


@contextmanager
def isolated(base, checkout):
    profile, state, pilot = (base / name for name in ('profile', 'capture', 'pilot'))
    for folder in (profile / 'AppData/Roaming', profile / 'AppData/Local', state, pilot, base / 'tmp'):
        folder.mkdir(parents=True)
    (pilot / 'sitecustomize.py').write_text(SITE_GUARD, encoding='utf-8')
    necessary = {'SYSTEMROOT', 'WINDIR', 'SYSTEMDRIVE', 'COMSPEC', 'PATHEXT', 'USERNAME', 'USERDOMAIN',
                 'OS', 'NUMBER_OF_PROCESSORS', 'PROCESSOR_ARCHITECTURE', 'PROGRAMDATA', 'PROGRAMFILES'}
    previous, cwd, sys_path = dict(os.environ), Path.cwd(), sys.path[:]
    env = {key: value for key, value in previous.items() if key.upper() in necessary}
    env.update(HOME=str(profile), USERPROFILE=str(profile), APPDATA=str(profile / 'AppData/Roaming'),
               LOCALAPPDATA=str(profile / 'AppData/Local'), TEMP=str(base / 'tmp'), TMP=str(base / 'tmp'),
               TMPDIR=str(base / 'tmp'), PATH=os.pathsep.join((str(Path(sys._base_executable).parent),
                                                             str(Path(os.environ['SystemRoot']) / 'System32'))),
               CLAUDE_CONFIG_DIR=str(profile / '.claude'), CODEX_HOME=str(profile / '.codex'),
               HEARWIRE_DIR=str(checkout), HW_MATRIX_CHECKOUT=str(checkout), HW_MATRIX_STATE=str(state),
               PYTHONPATH=str(pilot), PYTHONDONTWRITEBYTECODE='1', PYTHONNOUSERSITE='1', PYTHONUTF8='1',
               HF_HUB_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1')
    try:
        os.environ.clear()
        os.environ.update(env)
        os.chdir(checkout)
        sys.path.insert(0, str(checkout))
        yield profile, state
    finally:
        sys.path[:] = sys_path
        os.chdir(cwd)
        os.environ.clear()
        os.environ.update(previous)


def service(role, gate, relay_stop, voice_model):
    checkout = Path.cwd()
    with (checkout / (role + '.console.log')).open('w', encoding='utf-8') as log, redirect_stdout(log), redirect_stderr(log):
        try:
            if role == 'hub':
                import hearwire
                import hub

                class ReportPort(hub.HubServer):
                    def __init__(self, *args, **kwargs):
                        super().__init__(*args, **kwargs)
                        (checkout / 'port').write_text(str(self.server_address[1]), encoding='ascii')

                hub.HubServer = ReportPort
                hub.Hub.prewarm_stt = lambda self: None
                sys.argv[:] = ['hearwire.py', 'hub', 'serve', '--port', '0']
                hearwire.main()
            elif role == 'relay':
                from hook import remote_relay

                lock = remote_relay.single_instance()
                if lock is None:
                    raise RuntimeError('proof follower could not lock its checkout')
                with lock:
                    remote_relay.relay_local({}, {}, stop=relay_stop)
            else:
                import capture_harness

                capture_harness.capture_output()
                import speaker

                # Match the install matrix's isolated speaker boundaries.
                speaker._single_instance = lambda: True
                speaker.Ducker = lambda *args: SimpleNamespace(hold=lambda: None, release=lambda **kw: None,
                                                              retry_repair=lambda: None)
                speaker.Speaker._default_out_id = lambda self: None
                if not voice_model:
                    speaker.Speaker._load_kokoro = lambda self: setattr(self, 'engine', 'kokoro')

                    def samples(self, *args, **kwargs):
                        yield self.np.full(speaker.SR // 8, 0.01, dtype=self.np.float32)

                    speaker.Speaker._synth_stream = samples
                    speaker.Speaker._synth_piece = samples
                play = speaker.Speaker.run

                def wait_to_play(self):
                    if gate.wait(120):
                        play(self)

                speaker.Speaker.run = wait_to_play
                speaker.main(['speaker.py', 'run'])
        except Exception as exc:
            print(repr(exc), file=log, flush=True)
            raise SystemExit(1) from exc


def wait_for(test, children, seconds=35):
    limit = time.monotonic() + seconds
    while time.monotonic() < limit:
        for child in children:
            if child.exitcode is not None:
                raise RuntimeError(f'{child.name} exited with code {child.exitcode}')
        try:
            if test():
                return
        except (FileNotFoundError, OSError, ValueError):
            pass
        time.sleep(.05)
    raise RuntimeError('timed out')


def unauthenticated():
    port = int(Path('port').read_text(encoding='ascii'))
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=1)
    try:
        connection.request('GET', '/v1/state')
        return connection.getresponse().status == 401
    finally:
        connection.close()


def speech_jobs():
    return [json.loads(path.read_bytes())['text'] for path in Path('spool').glob('*.json')]


def proof(profile, state, voice_model):
    import hub_store as store
    import windows_acl

    root = profile / DIRECTORY
    for folder in (root, profile / '.hearwire'):
        windows_acl.create_private_directory(folder)
    store.initialize(root)
    (root / 'local-seen').mkdir()
    with store.locked(root):
        store.register(root, DEVICE, 'Proof PC', 'windows', 'desktop', 'local')
    ctx = multiprocessing.get_context('spawn')
    gate, relay_stop = ctx.Event(), ctx.Event()
    children = []
    stage_name = 'start hub, follower and captured speaker'
    try:
        for role in ('hub', 'relay', 'speaker'):
            child = ctx.Process(target=service, args=(role, gate, relay_stop, voice_model), name=role)
            child.start()
            children.append(child)
        wait_for(lambda: Path('relay-heartbeat').is_file() and Path('heartbeat').is_file(), children)
        print(f'PASS {stage_name}', flush=True)
        stage_name = 'API rejects a request without a key (401)'
        wait_for(unauthenticated, children)
        print(f'PASS {stage_name}', flush=True)
        stage_name = 'local hook queues one reply for this speaker'
        event = dict(hook_event_name='Stop', session_id='proof-local', last_assistant_message=DIRECT)
        result = subprocess.run([sys.executable, '-B', str(Path.cwd() / 'hook/speak.py')],
                                input=json.dumps(event).encode(), capture_output=True, timeout=20, check=True,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        if result.stdout or result.stderr:
            raise RuntimeError('the hook emitted output')
        wait_for(lambda: speech_jobs() == [DIRECT], children)
        print(f'PASS {stage_name}', flush=True)
        stage_name = 'follower queues one reply from another origin'
        with store.locked(root):
            store.append_event(root, dict(hook_event_name='Stop', session_id='proof-forwarded', _origin=OTHER,
                                          last_assistant_message=FORWARDED), already_locked=True)
        wait_for(lambda: sorted(speech_jobs()) == sorted([DIRECT, FORWARDED]), children)
        time.sleep(.8)  # Let the follower drain any replay of either record before releasing the speaker.
        if sorted(speech_jobs()) != sorted([DIRECT, FORWARDED]):
            raise RuntimeError('a reply was lost or queued twice')
        print(f'PASS {stage_name}', flush=True)
        stage_name = 'speaker drains both replies into the audio capture'
        gate.set()
        capture = state / 'audio.f32'
        def played():
            log = Path('hearwire-speaker.log').read_text(encoding='utf-8')
            return (not speech_jobs() and capture.stat().st_size > 0 and
                    sum('spoke speak ' in line for line in log.splitlines()) == 2)

        wait_for(played, children, seconds=90 if voice_model else 35)
        print(f'PASS {stage_name}', flush=True)
        return True
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f'FAIL {stage_name} ({exc})', flush=True)
        return False
    finally:
        relay_stop.set()
        gate.set()
        Path('stop').touch()
        for child in reversed(children):
            if child.name == 'speaker':
                child.join(5)
            elif child.name == 'relay':
                child.join(25)  # A hook already running has a 20-second timeout.
            if child.is_alive():
                child.terminate()
            child.join(5)
            if child.is_alive():
                child.kill()
                child.join(5)
            if child.is_alive():
                raise RuntimeError(f'{child.name} is still running')
            child.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--voice-model', action='store_true', help='load the already installed Kokoro models')
    args = parser.parse_args()
    if sys.platform != 'win32':
        parser.error('run this proof on native Windows')
    sys.dont_write_bytecode = True
    try:
        with tempfile.TemporaryDirectory(prefix='hearwire-hub-proof-') as directory:
            base = Path(directory).resolve()
            checkout = stage(base, args.voice_model)
            with isolated(base, checkout) as (profile, state):
                success = proof(profile, state, args.voice_model)
        print('PASS stopped child processes and removed the temporary checkout', flush=True)
        return 0 if success else 1
    except (OSError, RuntimeError) as exc:
        print(f'FAIL proof setup or cleanup ({exc})', flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
