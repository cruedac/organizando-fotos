"""Centralized exclusions for local and network multimedia discovery."""

EXCLUDED_DIRECTORY_NAMES = frozenset({
    '$recycle.bin',
    'recycler',
    'system volume information',
    'recovery',
    '$winreagent',
    'config.msi',
})

EXCLUDED_FILE_NAMES = frozenset({
    'pagefile.sys',
    'swapfile.sys',
    'hiberfil.sys',
})


def is_excluded_directory(name: str) -> bool:
    return name.casefold() in EXCLUDED_DIRECTORY_NAMES


def is_excluded_file(name: str) -> bool:
    folded = name.casefold()
    return (
        folded in EXCLUDED_FILE_NAMES
        or folded == 'dumpstack.log'
        or folded.startswith('dumpstack.log.')
    )
