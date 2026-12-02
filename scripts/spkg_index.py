"""Pin every index.meta package to its complete .spkg archive bytes."""

import argparse
import hashlib
import os
import tempfile
from pathlib import Path


def _archive_metadata(path):
    digest = hashlib.sha256()
    size = 0
    with path.open('rb') as archive:
        for chunk in iter(lambda: archive.read(1024 * 1024), b''):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def refresh_index(index_path):
    """Atomically add exact archive SHA-256 and byte size to every stanza."""
    index_path = Path(index_path)
    text = index_path.read_text(encoding='utf-8')
    stanzas = text.strip().split('\n\n')
    if not text.strip():
        raise ValueError('empty index.meta')
    seen = set()
    updated = []
    for stanza in stanzas:
        lines = stanza.splitlines()
        names = [line[6:].strip() for line in lines if line.startswith('name: ')]
        if len(names) != 1:
            raise ValueError('each stanza needs exactly one name')
        name = names[0]
        if (not name or name in ('.', '..') or '/' in name or '\\' in name
                or any(ord(char) < 33 for char in name)):
            raise ValueError(f'unsafe package name: {name!r}')
        if name in seen:
            raise ValueError(f'duplicate package name: {name}')
        seen.add(name)
        archive = index_path.parent / f'{name}.spkg'
        digest, size = _archive_metadata(archive)
        lines = [line for line in lines if not line.startswith(('sha256:', 'size:'))]
        lines.extend((f'sha256: {digest}', f'size: {size}'))
        updated.append('\n'.join(lines))
    data = ('\n\n'.join(updated) + '\n').encode('utf-8')
    if data == index_path.read_bytes():
        return len(seen)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.index.meta.', dir=index_path.parent, delete=False) as file:
            temp = Path(file.name)
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temp, index_path.stat().st_mode & 0o777)
        os.replace(temp, index_path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)
    return len(seen)


def write_pinned_index(index_path, stanzas):
    """Publish a complete index only after every archive has been hashed."""
    index_path = Path(index_path)
    candidate = None
    try:
        with tempfile.NamedTemporaryFile(prefix='.index.meta.candidate.',
                                         dir=index_path.parent, delete=False) as file:
            candidate = Path(file.name)
            file.write('\n'.join(stanzas[name] for name in sorted(stanzas)).encode('utf-8'))
        if stanzas:
            refresh_index(candidate)
        if index_path.exists():
            os.chmod(candidate, index_path.stat().st_mode & 0o777)
        os.replace(candidate, index_path)
    finally:
        if candidate is not None:
            candidate.unlink(missing_ok=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('index_meta', type=Path)
    args = parser.parse_args()
    print(f'Pinned {refresh_index(args.index_meta)} archives')
