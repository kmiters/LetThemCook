"""Finish the Chef tool restrictions in the actual Herdr terminal before exec."""
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys

if __name__ == '__main__':
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from ltc_supervisor import supervisor_role


def inventory(executable, overrides=()):
    # mcp list can contain credentials. Never print it, including on failure.
    result = subprocess.run([executable, '--disable', 'plugins', '--disable', 'apps',
                             *overrides, 'mcp', 'list', '--json'], capture_output=True, timeout=15)
    if result.returncode:
        raise ValueError('Cannot inspect Codex MCP configuration')
    servers = json.loads(result.stdout)
    if not isinstance(servers, list):
        raise ValueError('Invalid Codex MCP inventory')
    if any(not isinstance(s, dict) or not isinstance(s.get('name'), str)
           or type(s.get('enabled')) is not bool for s in servers):
        raise ValueError('Invalid Codex MCP inventory entry')
    return servers


def server_names(executable):
    names = {s['name'] for s in inventory(executable)}
    # An untrusted checkout's config may become active after the initial trust
    # dialog. Inventory its declared names as data, without granting trust.
    config_home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex').resolve()
    for parent in (Path.cwd(), *Path.cwd().parents):
        path = parent / '.codex' / 'config.toml'
        if path.parent.resolve() != config_home and path.is_file():
            try:
                import tomllib
            except ImportError:
                raise ValueError('Inspecting checkout Codex settings requires Python 3.11+')
            with path.open('rb') as handle:
                config = tomllib.load(handle)
            local_names = set(config.get('mcp_servers', {}))
            for profile in config.get('profiles', {}).values():
                local_names.update(profile.get('mcp_servers', {}))
            if local_names - names:
                raise ValueError('Project declares MCP servers outside the active inventory. '
                                 'Review native workspace trust and configuration before launch.')
    if 'ltc_chef' in names or any(not re.fullmatch(r'[a-zA-Z0-9_-]+', name) for name in names):
        raise ValueError('Cannot isolate MCP names (ltc_chef is reserved)')
    return sorted(names)


def main():
    executable = shutil.which('codex')
    if not executable:
        raise ValueError('Cannot find Codex in Chef terminal')
    argv = sys.argv[1:]
    metadata = None
    if argv[:1] == ['--ltc-policy']:
        metadata, argv = argv[1:6], argv[6:]
    restrictions = []
    for name in server_names(executable):
        restrictions.extend(['-c', f'mcp_servers.{name}.enabled=false'])
    server = next((arg for arg in argv if arg.startswith('mcp_servers.ltc_chef=')), None)
    if server is None:
        raise ValueError('Missing Chef server configuration')
    effective = inventory(executable, [*restrictions, '-c', server])
    if [s['name'] for s in effective if s['enabled']] != ['ltc_chef']:
        raise ValueError('Cannot confirm exclusive Chef MCP configuration')
    if metadata:
        from ltc_chef_policy import guarded_launch

        policy_end = next(i for i, arg in enumerate(argv) if arg in ('--', 'resume', 'exec'))
        guarded_launch('codex', executable, metadata, [*restrictions, *argv[:policy_end]],
                       [*restrictions, *argv])
    os.execv(executable, [executable, *restrictions, *argv])


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, TypeError, KeyError, AttributeError, StopIteration,
            sqlite3.Error, subprocess.SubprocessError) as error:
        sys.exit(f'{supervisor_role(Path.cwd())} startup blocked before Codex launch: {error}')
