"""Named, private store account profiles."""
import hashlib
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4


STORE_FIELDS = {
    'apple': ('issuerId', 'keyId', 'keyPath'),
    'google': ('serviceAccountPath',),
}
ACCOUNT_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]*')


def accounts_dir():
    override = os.getenv('VB_TRANSPORTER_ACCOUNTS_DIR')
    return Path(override).expanduser() if override else Path.home() / '.config' / 'vb-transporter'


def account_path(name):
    if not isinstance(name, str) or not ACCOUNT_NAME.fullmatch(name):
        raise ValueError('Use an account name starting with a letter or digit and containing only letters, digits, underscores or hyphens.')
    return accounts_dir() / (name + '.json')


def read_account(path):
    try:
        profile = json.loads(path.read_text(encoding='utf-8'))
    except ValueError:
        raise ValueError('The account profile must be a readable JSON object.') from None
    if not isinstance(profile, dict):
        raise ValueError('The account profile must be a JSON object.')
    return profile


def _missing_fields(fields, required):
    return [field for field in required if not isinstance(fields.get(field), str) or not fields[field].strip()]


def list_accounts():
    result = []
    for path in sorted(accounts_dir().glob('*.json')):
        if not ACCOUNT_NAME.fullmatch(path.stem) or not path.is_file():
            continue
        try:
            profile = read_account(path)
        except (OSError, ValueError):
            continue
        stores = [store for store, required in STORE_FIELDS.items()
                  if isinstance(profile.get(store), dict) and not _missing_fields(profile[store], required)]
        result.append({'name': path.stem, 'stores': stores})
    return result


def credential_file(value):
    try:
        path = Path(value).expanduser()
        if not path.is_absolute() or not path.is_file():
            raise OSError
        path = path.resolve(strict=True)
        with path.open('rb'):
            pass
    except (OSError, RuntimeError, TypeError, ValueError):
        raise ValueError('Supply an absolute path to a readable credential file.') from None
    return path


def _account_fields(store, fields):
    required = STORE_FIELDS.get(store)
    if not required:
        raise ValueError('Select Apple or Google for the account.')
    allowed = (*required, 'teamId') if store == 'apple' else required
    if any(field not in allowed and value is not None for field, value in fields.items()):
        raise ValueError('Use credential options for the selected store.')
    missing = _missing_fields(fields, required)
    if missing:
        raise ValueError('Configure ' + ', '.join(missing) + ' for the account.')
    values = {field: fields[field].strip() for field in required}
    path_field = 'keyPath' if store == 'apple' else 'serviceAccountPath'
    values[path_field] = str(credential_file(values[path_field]))
    team = fields.get('teamId')
    if team is not None:
        if not isinstance(team, str) or not re.fullmatch(r'[A-Za-z0-9]{10}', team.strip()):
            raise ValueError('The Apple Team ID must contain exactly 10 ASCII letters or digits.')
        values['teamId'] = team.strip().upper()
    return values


def _write_account(path, profile):
    output = tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False)
    temporary = Path(output.name)
    try:
        with output:
            json.dump(profile, output, indent=2, ensure_ascii=False)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


@contextmanager
def _key_directory(parent, name):
    try:
        os.mkdir(name, mode=0o700, dir_fd=parent)
    except FileExistsError:
        pass
    else:
        os.fsync(parent)
    try:
        directory = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except OSError:
        raise ValueError('Use regular directories for managed Apple keys.') from None
    try:
        os.fchmod(directory, 0o700)
        yield directory
    finally:
        os.close(directory)


def _open_key(path, directory=None):
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    try:
        source = os.fdopen(os.open(path, flags, dir_fd=directory), 'rb')
    except OSError:
        raise ValueError('Supply a readable regular file for the Apple key.') from None
    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
        source.close()
        raise ValueError('Supply a readable regular file for the Apple key.')
    return source


def _key_digest(source, output=None):
    digest = hashlib.sha256()
    for data in iter(lambda: source.read(64 * 1024), b''):
        digest.update(data)
        if output is not None:
            output.write(data)
    return digest.hexdigest()


def _publish_apple_key(directory, source_path):
    temporary = '.key-' + uuid4().hex
    with _open_key(source_path) as source:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
        try:
            with os.fdopen(descriptor, 'wb') as output:
                os.fchmod(output.fileno(), 0o600)
                digest = _key_digest(source, output)
                output.flush()
                os.fsync(output.fileno())
            filename = 'key-' + digest + '.p8'
            try:
                os.link(temporary, filename, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
            except FileExistsError:
                with _open_key(filename, directory) as installed:
                    mode = stat.S_IMODE(os.fstat(installed.fileno()).st_mode)
                    if mode != 0o600 or _key_digest(installed) != digest:
                        raise ValueError('An existing managed Apple key has unexpected permissions or contents.')
            os.fsync(directory)
            return filename
        finally:
            os.unlink(temporary, dir_fd=directory)


def _managed_apple_key(state_dir, name, source_path):
    descriptor = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with _key_directory(descriptor, 'keys') as keys, _key_directory(keys, name) as key_parent:
            filename = _publish_apple_key(key_parent, source_path)
    finally:
        os.close(descriptor)
    return str(state_dir.resolve(strict=True) / 'keys' / name / filename)


def save_account(name, store, fields):
    import fcntl

    path = account_path(name)
    credentials = _account_fields(store, fields)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if store == 'apple' and path.parent.is_symlink():
        raise ValueError('Use a regular directory for named accounts.')
    lock = path.with_suffix('.lock')
    descriptor = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, 'r+') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if path.is_symlink():
            raise ValueError('Use a regular JSON file for the named account.')
        profile = read_account(path) if path.exists() else {}
        previous = profile.get(store, {})
        if not isinstance(previous, dict):
            raise ValueError('The existing store account must be a JSON object.')
        if store == 'apple':
            credentials['keyPath'] = _managed_apple_key(path.parent, name, credentials['keyPath'])
        profile[store] = {**previous, **credentials}
        _write_account(path, profile)
