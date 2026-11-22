"""Attach policy verification to the existing project-bound Chef tool catalog."""
import os
from pathlib import Path
import sys

BIN = Path(__file__).resolve().parent
sys.path.insert(0, str(BIN))
import ltc_chef_tools as tools


if __name__ == '__main__':
    harness, database, project, checkout = sys.argv[1:]
    tools.COMMANDS['verify_test'] = ('ltc-chef-test', ('@project', 'test_profile'), ('member',))
    os.chdir(BIN)
    tools.serve(Path(database).resolve(strict=True), project, Path(checkout).resolve(strict=True), harness)
