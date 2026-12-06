"""Verified, atomic, lossless archival of finished PCM WAV recordings."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
from urllib.parse import quote


def probe(path: Path) -> dict:
    data = json.loads(subprocess.check_output([
        'ffprobe', '-v', 'error', '-show_streams', '-of', 'json', str(path),
    ], text=True, timeout=60))
    streams = data['streams']
    if len(streams) != 1 or streams[0]['codec_type'] != 'audio':
        raise ValueError('Expected exactly one audio stream')
    return streams[0]


def pcm_hash(path: Path) -> str:
    # The hash muxer streams the full decoded signal without loading it into RAM.
    return subprocess.check_output([
        'ffmpeg', '-v', 'error', '-xerror', '-i', str(path), '-map', '0:a:0',
        '-c:a', 'pcm_s32le', '-f', 'hash', '-hash', 'sha256', '-',
    ], text=True, timeout=7200).strip()


def update_references(source: Path, target: Path, extra_roots=()) -> list[str]:
    roots = [source.with_suffix(''), *extra_roots]
    changed = []
    replacements = [(source.name, target.name), (quote(source.name), quote(target.name))]
    for root in roots:
        if not root.is_dir():
            continue
        for path in root.rglob('*'):
            if path.suffix not in {'.md', '.txt', '.html', '.json', '.command'} or path.is_symlink():
                continue
            old = path.read_text(encoding='utf-8')
            new = old
            for a, b in replacements:
                new = new.replace(a, b)
            if new == old:
                continue
            fd, temp = tempfile.mkstemp(prefix='.' + path.name, dir=path.parent)
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                    handle.write(new)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temp, path.stat().st_mode & 0o777)
                os.replace(temp, path)
            finally:
                if os.path.exists(temp):
                    os.unlink(temp)
            changed.append(str(path))
    return changed


def archive_wav(source: Path, *, reference_roots=()) -> Path:
    """Remove a finished WAV only after full PCM and format verification.

    On failure the source remains. Existing FLACs are verified, never overwritten;
    this also makes retries after an interrupted migration safe.
    """
    source = Path(source)
    if source.suffix.lower() != '.wav':
        return source
    if source.is_symlink() or source.stem.endswith(('.mic', '.system')):
        raise ValueError('Refusing to archive a symlink or capture intermediate')
    initial = source.stat()
    info = probe(source)
    if info['codec_name'] not in {'pcm_s16le', 'pcm_s24le', 'pcm_s32le'}:
        raise ValueError('Only integer PCM WAVs can be archived losslessly here')
    target = source.with_suffix('.flac')
    temporary = None
    try:
        candidate = target
        if not target.exists():
            fd, name = tempfile.mkstemp(prefix='.' + source.stem + '-', suffix='.flac', dir=source.parent)
            os.close(fd)
            temporary = Path(name)
            candidate = temporary
            subprocess.run([
                'ffmpeg', '-v', 'error', '-xerror', '-y', '-i', str(source),
                '-map', '0:a:0', '-map_metadata', '0', '-c:a', 'flac',
                '-compression_level', '8', str(candidate),
            ], check=True, capture_output=True, timeout=7200)
        result = probe(candidate)
        for field in ('sample_rate', 'channels'):
            if result.get(field) != info.get(field):
                raise ValueError('FLAC changed ' + field)
        # FFmpeg stores nonstandard FLAC layouts in a channel-mask comment.
        if info.get('channel_layout') and result.get('channel_layout') != info['channel_layout']:
            raise ValueError('FLAC changed channel layout')
        digest = pcm_hash(source)
        if pcm_hash(candidate) != digest:
            raise ValueError('Decoded audio differs; WAV retained')
        current = source.stat()
        if (current.st_ino, current.st_size, current.st_mtime_ns) != (initial.st_ino, initial.st_size, initial.st_mtime_ns):
            raise ValueError('WAV changed during archival; source retained')
        if temporary:
            os.chmod(temporary, initial.st_mode & 0o777)
            os.utime(temporary, ns=(initial.st_atime_ns, initial.st_mtime_ns))
            with temporary.open('rb') as handle:
                os.fsync(handle.fileno())
            # Hard-link publication is atomic and refuses to replace a concurrent file.
            os.link(temporary, target)
            temporary.unlink()
            temporary = None
        changed = update_references(source, target, reference_roots)
        audit = source.with_suffix('.audio-archive.json')
        record = {'source': str(source), 'target': str(target), 'pcm_sha256': digest,
                  'source_bytes': initial.st_size, 'target_bytes': target.stat().st_size,
                  'sample_rate': info['sample_rate'], 'channels': info['channels'],
                  'channel_layout': info.get('channel_layout'), 'references_updated': changed}
        with audit.open('w') as handle:
            json.dump(record, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        # All new data and references exist before the sole original is removed.
        current = source.stat()
        if (current.st_size, current.st_mtime_ns) != (initial.st_size, initial.st_mtime_ns):
            raise ValueError('WAV changed before removal; source retained')
        source.unlink()
        return target
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
