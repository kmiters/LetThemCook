"""Lifecycle and readiness checks for the managed usage dashboard."""
import os
from pathlib import Path
import sys

from ltc_service_board import RegistryBackend
from ltc_service_runtime import CHECK_TIMEOUT, Owned


REGISTRY_HEADER = 'X-LTC-Usage-Registry'
FONT = '/fonts/InterVariable.woff2'


class UsageBackend(RegistryBackend):
    def response_timeout(self, path):
        # The first aggregate request indexes the host's usage history.
        return 30 if path == '/api/usage' else CHECK_TIMEOUT

    def probe(self):
        self.probe_health(REGISTRY_HEADER, self.spec['identity'], ['/', FONT], fonts=(FONT,))

    @classmethod
    def start(cls, spec, port, log, lock):
        launcher = Path(__file__).with_name('ltc-usage')
        argv = [sys.executable, str(launcher), '--serve', '--port', str(port),
                '--attribution-db', spec['path'], '--require-registry', spec['identity']]
        worker = Owned(argv, launcher.parent, os.environ, log, lock)
        return cls(spec, worker, port)
