"""Display names for the installation Boss and project Chefs."""
from pathlib import Path

INSTALLATION = Path(__file__).resolve().parents[1]
INSTALLATION_NAME = 'Let Them Cook'
CHEF_PREFIXES = ('Chef @ ', '👨‍🍳 Chef @ ')
BOSS_PREFIX = 'Boss @ '
LEGACY_BOSS_PREFIX = '🙆 ' + BOSS_PREFIX


def supervisor_role(checkout):
    return 'Boss' if checkout and Path(checkout).resolve() == INSTALLATION else 'Chef'


def project_supervisor_role(project):
    # Older read-only registry layouts can lack a checkout column.
    return supervisor_role(project['path'] if 'path' in project.keys() else None)


def supervisor_label(role, project):
    if role == 'Boss':
        return BOSS_PREFIX + INSTALLATION_NAME
    return CHEF_PREFIXES[0] + project


def supervisor_tab(role, project):
    label = supervisor_label(role, project)
    return label if role == 'Boss' else '👨‍🍳 ' + label


def supervisor_tab_names(role, project):
    labels = (project, INSTALLATION_NAME) if role == 'Boss' else (project,)
    names = {prefix + label for prefix in CHEF_PREFIXES for label in labels}
    names.add(supervisor_tab(role, project))
    if role == 'Boss':
        names.add(LEGACY_BOSS_PREFIX + INSTALLATION_NAME)
    return names


def is_supervisor_tab(tab):
    return (tab.get('name') or '').startswith((*CHEF_PREFIXES, BOSS_PREFIX, LEGACY_BOSS_PREFIX))
