"""Portal restore token 的持久化与安全读取。"""
import json
import os
from pathlib import Path
import stat
import tempfile


def load_restore_token(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    with os.fdopen(fd) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError('Restore state must be a private file owned by this user')
        if info.st_size > 8192:
            raise RuntimeError('Restore state exceeds size limit')
        content = stream.read(8193)
        if len(content) > 8192:
            raise RuntimeError('Restore state exceeds size limit')
        data = json.loads(content)
    if not isinstance(data, dict):
        raise RuntimeError('Invalid restore state')
    token = data.get('restore_token')
    if data.get('version') != 1 or not isinstance(token, str) or not 0 < len(token) <= 4096:
        raise RuntimeError('Invalid restore state')
    return token


def save_restore_token(path, token):
    if not isinstance(token, str) or not 0 < len(token) <= 4096:
        raise RuntimeError('Portal returned an invalid restore token')
    payload = json.dumps(dict(version=1, restore_token=token), ensure_ascii=False).encode('utf-8')
    if len(payload) > 8192:
        raise RuntimeError('Restore state exceeds size limit')
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.uurb-restore-', dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
