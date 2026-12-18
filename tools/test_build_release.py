"""Release builder regression checks; run with pinned build dependencies installed."""
import hashlib
import subprocess
import tempfile
import zipfile
import struct
import unittest
from pathlib import Path
from unittest import mock
import build_release

COMMIT = subprocess.check_output(['git', '-C', str(build_release.ROOT), 'rev-parse', 'HEAD'], text=True).strip()


class BuilderTests(unittest.TestCase):
    def test_nonempty_output_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp)
            (output / 'keep').write_text('keep')
            with self.assertRaisesRegex(ValueError, 'empty'):
                build_release.build(COMMIT, output)
            self.assertEqual((output / 'keep').read_text(), 'keep')

    def test_mismatched_builds_publish_nothing(self):
        real_run = build_release.subprocess.run
        calls = []
        def fake_run(args, *a, **kw):
            if len(args) > 2 and args[1:3] == ['-m', 'hatchling']:
                dist = Path(kw['cwd']) / 'dist'
                dist.mkdir()
                calls.append(len(calls))
                (dist / 'example.whl').write_bytes(str(calls[-1]).encode())
                return None
            return real_run(args, *a, **kw)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(build_release.subprocess, 'run', side_effect=fake_run):
            output = Path(tmp) / 'out'
            with self.assertRaisesRegex(ValueError, 'do not match'):
                build_release.build(COMMIT, output)
            self.assertFalse(output.exists())

    def test_untracked_file_does_not_change_wheel(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            build_release.build(COMMIT, tmp / 'before')
            # The random file is deliberately inside the checkout but outside the commit.
            with tempfile.NamedTemporaryFile(prefix='release_untracked_', suffix='.py', dir=build_release.ROOT / 'src' / 'hivemind', delete=False) as marker:
                marker_path = Path(marker.name)
                marker.write(b'# untracked source must not enter the wheel\n')
            try:
                build_release.build(COMMIT, tmp / 'after')
            finally:
                marker_path.unlink()
            first = next((tmp / 'before').glob('*.whl')).read_bytes()
            second = next((tmp / 'after').glob('*.whl')).read_bytes()
            self.assertEqual(hashlib.sha256(first).digest(), hashlib.sha256(second).digest())
            wheel = next((tmp / 'before').glob('*.whl'))
            modified = bytearray(first)
            with zipfile.ZipFile(wheel) as archive:
                expected = [(i.filename, archive.read(i), i.date_time, i.external_attr) for i in archive.infolist()]
                offset = archive.start_dir
                for _ in archive.infolist():
                    self.assertEqual(modified[offset:offset + 4], b'PK\x01\x02')
                    modified[offset + 5] = 0
                    lengths = struct.unpack_from('<HHH', modified, offset + 28)
                    offset += 46 + sum(lengths)
            wheel.write_bytes(modified)
            build_release.canonicalize_creator(wheel)
            self.assertEqual(wheel.read_bytes(), first)
            with zipfile.ZipFile(wheel) as archive:
                self.assertEqual(expected, [(i.filename, archive.read(i), i.date_time, i.external_attr) for i in archive.infolist()])
                self.assertTrue(all(i.create_system == 3 for i in archive.infolist()))


if __name__ == '__main__':
    unittest.main()
