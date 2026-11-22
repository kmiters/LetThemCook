"""Inspect local onboarding dependencies without installing or starting them."""

from pathlib import Path
import plistlib
import re
import shutil
import subprocess
import sys

from ltc_service_runtime import tailscale_json


INSTALL = {
    'git': 'On macOS with Homebrew run brew install git. Otherwise use https://git-scm.com/install.',
    'python3': 'On macOS with Homebrew run brew install python. Otherwise use https://www.python.org/downloads/.',
    'bash': 'On macOS with Homebrew run brew install bash. Otherwise install Bash with your OS package manager.',
    'herdr-app': 'Install Herdr Desktop from https://herdr.dev/ and put herdr-app on PATH.',
    'hc': 'Install Herdr Core from https://herdr.dev/core/ and put hc on PATH.',
    'codex': 'On macOS with Homebrew run brew install --cask codex. Otherwise use https://developers.openai.com/codex/cli/.',
    'claude': 'On macOS with Homebrew run brew install --cask claude-code. Otherwise use https://code.claude.com/docs/en/setup.',
    'tailscale': 'On macOS with Homebrew run brew install --cask tailscale-app. Otherwise use https://tailscale.com/download.',
    'chrome': 'On macOS with Homebrew run brew install --cask google-chrome. Otherwise use https://www.google.com/chrome/.',
}


def require_command(name):
    executable = shutil.which(name)
    if not executable:
        raise ValueError(f'Missing command: {name}. {INSTALL[name]}')
    return executable


def version(argv):
    result = subprocess.run(argv, text=True, capture_output=True, check=True, timeout=5)
    return next(iter(result.stdout.splitlines() or result.stderr.splitlines()), '').strip()


def cli_version(name):
    executable = require_command(name)
    flags = ['--no-daemon', '--approve-for-me'] if name == 'codex' else []
    try:
        installed = version([executable, *flags, '--version'])
        if not installed:
            raise ValueError('Empty version response.')
        return installed
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f'{name} version or required options could not be verified. {INSTALL[name]}') from error


def chrome_version():
    if sys.platform == 'darwin':
        for base in (Path('/Applications'), Path.home() / 'Applications'):
            contents = base / 'Google Chrome.app/Contents'
            if (contents / 'MacOS/Google Chrome').is_file():
                with (contents / 'Info.plist').open('rb') as info:
                    return plistlib.load(info).get('CFBundleShortVersionString', '')
    else:
        for command in ('google-chrome', 'chromium'):
            if shutil.which(command):
                return version([command, '--version'])
    return None


def inspect_project_services():
    binary = shutil.which('tailscale')
    status = {'local': 'available' if shutil.which('lsof') else 'lsof_missing', 'tailnet': 'cli_missing'}
    if not binary:
        return status
    try:
        node = tailscale_json(binary, 'status', '--json')
    except ValueError:
        return {**status, 'tailnet': 'unavailable'}
    if node.get('BackendState') != 'Running':
        return {**status, 'tailnet': 'stopped', 'backend_state': node.get('BackendState')}
    tailnet = node.get('CurrentTailnet') or {}
    device = node.get('Self') or {}
    name = (device.get('DNSName') or '').rstrip('.').lower()
    if not device.get('Online') or not tailnet.get('MagicDNSEnabled') or not name:
        return {**status, 'tailnet': 'magicdns_unavailable'}
    return {**status, 'tailnet': 'running', 'http_tunnel': node.get('TUN') is True,
            'https_eligible': name in (node.get('CertDomains') or [])}


def inspect_dependencies(harness, inspect_desktop):
    dependencies = {}
    for name in ('python3', 'git', 'bash', 'herdr-app', 'hc', harness, 'tailscale', 'chrome'):
        item = {'required': name not in ('tailscale', 'chrome')}
        try:
            if name == 'python3':
                installed = sys.version.split()[0]
                compatible = sys.version_info >= (3, 9)
            elif name == 'chrome':
                installed, compatible = chrome_version(), True
            else:
                installed = cli_version(name) if shutil.which(name) else None
                compatible = name != 'git' or installed is None or git_supported(installed)
            if installed is None:
                item.update(status='missing', next=INSTALL[name])
            elif not compatible:
                item.update(status='incompatible', version=installed, next=INSTALL[name])
            else:
                item.update(status='available', version=installed or None)
        except (OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException) as error:
            item.update(status='unverified', next=str(error) if isinstance(error, ValueError) else INSTALL[name])
        dependencies[name] = item

    desktop = {'status': 'unverified'}
    if dependencies['herdr-app']['status'] == 'available':
        try:
            inspect_desktop()
            desktop = {'status': 'reachable'}
        except ValueError as error:
            desktop['next'] = str(error)
    ready = desktop['status'] == 'reachable' and all(
        item['status'] == 'available' for item in dependencies.values() if item['required'])
    return {'status': 'ready' if ready else 'blocked', 'harness': harness,
            'platform': sys.platform, 'dependencies': dependencies, 'desktop': desktop,
            'project_services': inspect_project_services()}


def git_supported(installed):
    match = re.search(r'\b(\d+)\.(\d+)', installed)
    return bool(match and tuple(map(int, match.groups())) >= (2, 31))
