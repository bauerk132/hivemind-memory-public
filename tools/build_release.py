"""Build the same committed source twice and publish only matching wheels."""
import argparse
import hashlib
import importlib.metadata as metadata
import io
import json
import os
from pathlib import Path, PurePosixPath
import platform
import re
import shutil
import subprocess
import struct
import sys
import tarfile
import tempfile
import zlib
import zipfile

ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / 'tools' / 'build-requirements.txt'


def run(*args, **kwargs):
    return subprocess.run(args, check=True, stdout=subprocess.PIPE, **kwargs).stdout


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def canonicalize_creator(wheel):
    """Change only the ZIP central-directory creator OS to Unix (3)."""
    data = bytearray(wheel.read_bytes())
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if archive.testzip() is not None:
            raise ValueError('invalid wheel payload CRC')
        offset = archive.start_dir
        for entry in entries:
            if data[offset:offset + 4] != b'PK\x01\x02' or offset + 46 > len(data):
                raise ValueError('invalid wheel central directory')
            name_len, extra_len, comment_len = struct.unpack_from('<HHH', data, offset + 28)
            end = offset + 46 + name_len + extra_len + comment_len
            if end > len(data):
                raise ValueError('truncated wheel central directory')
            data[offset + 5] = 3
            offset = end
        if data[offset:offset + 4] != b'PK\x05\x06':
            raise ValueError('unsupported wheel central directory format')
    wheel.write_bytes(data)


def build(commit, output):
    if not re.fullmatch(r'[0-9a-f]{40}', commit):
        raise ValueError('commit must be a full lowercase 40-character Git SHA')
    actual = run('git', '-C', str(ROOT), 'rev-parse', '--verify', commit + '^{commit}', text=True).strip()
    if actual != commit:
        raise ValueError('commit did not resolve to itself')
    versions = {}
    for line in REQUIREMENTS.read_text(encoding='utf-8-sig').splitlines():
        name, version = line.strip().split('==')
        installed = metadata.version(name)
        if installed != version:
            raise ValueError(f'{name} must be {version}, found {installed}')
        versions[name] = installed
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError('output directory must be new or empty')
    epoch = max(315532800, int(run('git', '-C', str(ROOT), 'show', '-s', '--format=%ct', commit, text=True).strip()))
    archive = run('git', '-c', 'core.autocrlf=false', '-C', str(ROOT), 'archive', '--format=tar', commit)
    env = {key: os.environ[key] for key in ('PATH', 'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'TMPDIR') if key in os.environ}
    env.update(SOURCE_DATE_EPOCH=str(epoch), PYTHONHASHSEED='0', TZ='UTC', PYTHONNOUSERSITE='1')
    with tempfile.TemporaryDirectory(prefix='hivemind-release-') as temp:
        wheels = []
        for name in ('first-source', 'second-source'):
            source = Path(temp) / name
            source.mkdir()
            with tarfile.open(fileobj=io.BytesIO(archive), mode='r:') as tar:
                for member in tar:
                    parts = PurePosixPath(member.name).parts
                    if (not parts or any(p in ('..', '.') for p in parts) or PurePosixPath(member.name).is_absolute()
                            or '\\' in member.name or ':' in member.name):
                        raise ValueError('unsafe archive path')
                    target = source.joinpath(*parts)
                    if not target.resolve().is_relative_to(source.resolve()):
                        raise ValueError('archive path escapes source directory')
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                    elif member.isfile():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with tar.extractfile(member) as src, target.open('wb') as dst:
                            shutil.copyfileobj(src, dst)
                    else:
                        raise ValueError('unsupported archive entry')
            dist = source / 'dist'
            subprocess.run([sys.executable, '-m', 'hatchling', 'build', '-t', 'wheel'], cwd=source, env=env, check=True)
            found = list(dist.glob('*.whl'))
            if len(found) != 1 or len(list(dist.iterdir())) != 1:
                raise ValueError('build must produce exactly one wheel')
            wheels.append(found[0])
        hashes = [digest(w) for w in wheels]
        if wheels[0].name != wheels[1].name or hashes[0] != hashes[1] or wheels[0].read_bytes() != wheels[1].read_bytes():
            raise ValueError('independent builds do not match')
        for wheel in wheels:
            canonicalize_creator(wheel)
        hashes = [digest(w) for w in wheels]
        if hashes[0] != hashes[1] or wheels[0].read_bytes() != wheels[1].read_bytes():
            raise ValueError('canonicalized builds do not match')
        manifest = {'schema_version': 1, 'commit': commit, 'source_date_epoch': epoch,
                    'wheel': {'filename': wheels[0].name, 'sha256': hashes[0]},
                    'builder': {'script_sha256': digest(Path(__file__)), 'requirements_sha256': digest(REQUIREMENTS)},
                    'environment': {'python': platform.python_version(), 'implementation': platform.python_implementation(),
                                    'platform': platform.platform(), 'zlib': zlib.ZLIB_RUNTIME_VERSION, 'build_dependencies': versions}}
        output.mkdir(parents=True, exist_ok=True)
        wheel_output = output / wheels[0].name
        manifest_output = output / 'manifest.json'
        try:
            shutil.copyfile(wheels[0], wheel_output)
            manifest_output.write_text(json.dumps(manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8', newline='\n')
        except OSError:
            wheel_output.unlink(missing_ok=True)
            manifest_output.unlink(missing_ok=True)
            raise
        print(json.dumps(manifest, indent=2, sort_keys=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--commit', required=True)
    parser.add_argument('--output-dir', required=True, type=Path)
    args = parser.parse_args()
    try:
        build(args.commit, args.output_dir.resolve())
    except (ValueError, OSError, subprocess.CalledProcessError, metadata.PackageNotFoundError, zipfile.BadZipFile, struct.error) as exc:
        print(f'build failed: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

