"""Run an explicitly configured store build and require fresh artifact output."""

import re
import stat
import subprocess
import sys
from pathlib import Path


VERSION_KEYS = {'google': 'versionCode', 'apple': 'buildNumber'}
BUILD_VALUE = re.compile(r'\{(artifact|version|versionCode|buildNumber)\}')


def artifact_path(store, app, root):
    raw = app.get('artifact')
    if not isinstance(raw, str) or not raw.strip() or Path(raw).is_absolute():
        raise ValueError(f'Provide platforms.{store}.artifact relative to the manifest directory.')
    suffix = '.aab' if store == 'google' else '.pkg' if app.get('platform') == 'MAC_OS' else '.ipa'
    path = (root / raw).resolve()
    if not path.is_relative_to(root) or path.suffix.lower() != suffix:
        raise ValueError(f'Provide a {suffix} artifact inside the manifest directory for {store}.')
    return path


def build_arguments(store, app, path):
    recipe = app.get('build')
    argv = recipe.get('argv') if isinstance(recipe, dict) else None
    if (not isinstance(argv, list) or not argv
            or any(not isinstance(arg, str) or not arg.strip() or '\0' in arg for arg in argv)):
        raise ValueError(f'Configure platforms.{store}.build.argv as a command and its arguments, '
                         'or build with the project’s release process and run without --build.')
    key = VERSION_KEYS[store]
    version = app.get('versionName') if store == 'google' else None
    values = {'artifact': str(path), 'version': version or app.get('version'), key: app.get(key)}

    def bind(match):
        name = match[1]
        value = values.get(name)
        if isinstance(value, bool) or not isinstance(value, (str, int)) or not str(value).strip():
            raise ValueError(f'Build argument {{{name}}} requires a value in platforms.{store}.')
        return str(value)

    return [BUILD_VALUE.sub(bind, arg) for arg in argv]


def file_state(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('The release artifact path must refer to a regular file.')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def build_release(store, app, root):
    """Build from the manifest directory, returning the produced signed artifact path."""
    if store not in VERSION_KEYS:
        raise ValueError('Unsupported store for release build.')
    root = Path(root).resolve()
    path = artifact_path(store, app, root)
    argv = build_arguments(store, app, path)
    before = file_state(path)
    try:
        result = subprocess.run(argv, cwd=root, stdin=subprocess.DEVNULL, stdout=sys.stderr, check=False)
    except (OSError, ValueError):
        raise ValueError(f'Could not start the configured {store} build command.') from None
    if result.returncode:
        raise ValueError(f'The {store} build failed with exit code {result.returncode}.')
    path = artifact_path(store, app, root)
    after = file_state(path)
    if not after or not after[2]:
        raise ValueError(f'The {store} build did not produce the configured nonempty artifact.')
    if after == before:
        raise ValueError(f'The {store} build left the configured artifact unchanged.')
    return path
