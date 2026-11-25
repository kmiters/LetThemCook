"""Attach to an existing local Herdr Core without invoking the auto-starting CLI."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import stat


class CoreError(ValueError):
    def __init__(self, kind):
        super().__init__(f'Herdr Core request failed ({kind})')
        self.kind = kind


class CoreUnavailable(OSError):
    def __init__(self):
        super().__init__('No listening Herdr Core socket for the bound session')


def socket_path(session):
    if (not isinstance(session, str) or not session or session != session.strip() or session in ('.', '..')
            or any(char in '/\\:*?"<>|' or ord(char) < 32 or 127 <= ord(char) <= 159
                   for char in session)):
        raise ValueError('Invalid Herdr session name')
    home = Path.home()
    config_home = Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config')
    try:
        with (config_home / 'herdr-core/config.toml').open('rb') as config:
            try:
                import tomllib
            except ModuleNotFoundError:
                raise ValueError('Reading Herdr configuration requires Python 3.11+') from None
            if 'socket' in tomllib.load(config):
                raise ValueError('Watcher recovery requires a session-specific default Herdr socket')
    except FileNotFoundError:
        pass
    runtime = os.environ.get('XDG_RUNTIME_DIR')
    system_runtime = Path('/run/user') / str(os.getuid())
    if runtime or system_runtime.is_dir():
        directory = Path(runtime or system_runtime) / 'herdr-core'
    else:
        state = Path(os.environ.get('XDG_STATE_HOME') or home / '.local/state')
        directory = state / 'herdr-core' / session
    path = directory / (session + '.sock')
    if not path.is_absolute():
        raise ValueError('Herdr socket path must be absolute')
    return path


@contextmanager
def existing_core(session):
    path = socket_path(session)
    try:
        metadata = path.lstat()
        parent = path.parent.stat()
    except FileNotFoundError:
        raise CoreUnavailable() from None
    if (metadata.st_uid != os.getuid() or not stat.S_ISSOCK(metadata.st_mode)
            or parent.st_uid != os.getuid() or parent.st_mode & 0o022):
        raise ValueError('Herdr socket is not in an owned local runtime directory')
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        try:
            client.connect(os.fspath(path))
        except (FileNotFoundError, ConnectionRefusedError):
            raise CoreUnavailable() from None
        with client.makefile('rb') as reader:
            yield Core(client, reader)


class Core:
    def __init__(self, client, reader):
        self.client = client
        self.reader = reader

    def request(self, method, params, timeout=3):
        request = {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params}
        self.client.settimeout(timeout)
        self.client.sendall(json.dumps(request).encode() + b'\n')
        line = self.reader.readline(1024 * 1024)
        if not line.endswith(b'\n'):
            raise OSError('Herdr Core disconnected or returned an oversized response')
        reply = json.loads(line)
        if not isinstance(reply, dict) or reply.get('jsonrpc') != '2.0' or reply.get('id') != 1:
            raise ValueError('Invalid Herdr Core response')
        error = reply.get('error')
        if isinstance(error, dict):
            data = error.get('data')
            kind = data.get('kind') if isinstance(data, dict) else None
            raise CoreError(kind if kind in ('not_found', 'name_taken', 'status_mismatch') else 'unavailable')
        result = reply.get('result')
        if not isinstance(result, dict):
            raise ValueError('Invalid Herdr Core result')
        return result

    def get(self, terminal):
        try:
            return self.request('terminal.get', {'terminal': terminal})
        except CoreError as error:
            if error.kind != 'not_found':
                raise
            return None

    def run_watcher(self, argv, name, labels, cwd):
        return self.request('terminal.run', {
            'argv': argv, 'name': name, 'labels': labels, 'cwd': str(cwd),
            'no_parent': True, 'outlive_parent': True, 'no_notify': True,
        }, timeout=25)


def get_terminal(session, address):
    with existing_core(session) as core:
        return core.get(address)


def send_idle_notice(session, address, prompt):
    with existing_core(session) as core:
        core.request('terminal.send', {'terminal': address, 'text': prompt, 'if': 'idle'}, timeout=10)
