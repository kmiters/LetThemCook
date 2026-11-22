"""Own the Usage listener used by CLI integration tests."""
from pathlib import Path
import select
import socket
import subprocess

LAUNCHER = Path(__file__).resolve().parents[1] / 'bin/ltc-usage'


def serve_usage(test, env, root, db):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    env.update(LTC_USAGE_PORT=str(port), LTC_USAGE_DB=str(db),
               CODEX_HOME=str(root / 'codex-fixture'), CLAUDE_CONFIG_DIR=str(root / 'claude-fixture'))
    process = subprocess.Popen([LAUNCHER, '--serve'], env=env, stdout=subprocess.PIPE, text=True)

    def stop():
        if process.poll() is None:
            process.terminate()
        try:
            process.wait(timeout=5)
        finally:
            process.stdout.close()

    test.addCleanup(stop)
    test.assertTrue(select.select([process.stdout], [], [], 5)[0], 'Usage did not start')
    url = f'http://127.0.0.1:{port}/'
    test.assertEqual(process.stdout.readline().strip(), url)
    return url
