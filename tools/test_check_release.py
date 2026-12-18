"""Fail-closed checks for release artifact identity."""
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
import zipfile

from check_release import extract_tests, validate, validate_payload


class ManifestValidation(unittest.TestCase):
    def test_archive_root_alias_and_traversal(self):
        def archive(name):
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tf:
                info = tarfile.TarInfo(name)
                info.size = 2
                tf.addfile(info, io.BytesIO(b"ok"))
            return buf.getvalue()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "root"
            root.mkdir()
            alias = root / ".." / "root"
            extract_tests(archive("tests/example.py"), alias)
            self.assertEqual((root / "tests/example.py").read_bytes(), b"ok")
            with self.assertRaises(ValueError): extract_tests(archive("../outside"), alias)
            self.assertFalse((root.parent / "outside").exists())

    def test_matching_sidecar_cannot_hide_wrong_same_version_module(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tf:
            contents = b"committed journal\n"
            info = tarfile.TarInfo("src/hivemind/journal.py")
            info.size = len(contents)
            tf.addfile(info, io.BytesIO(contents))
        with tempfile.TemporaryDirectory() as d:
            wheel = Path(d) / "hivemind_memory-0.2.6-py3-none-any.whl"
            with zipfile.ZipFile(wheel, "w") as zf:
                zf.writestr("hivemind/journal.py", "other journal\n")
            commit = "a" * 40
            manifest = wheel.with_suffix(".json")
            manifest.write_text(json.dumps({"commit": commit, "wheel": {"filename": wheel.name,
                "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}}), encoding="utf-8")
            validate(wheel, manifest, commit)
            with self.assertRaises(ValueError): validate_payload(wheel, archive.getvalue())

    def test_identity_and_tampering(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            wheel = root / "hivemind_memory-0.2.6-py3-none-any.whl"
            wheel.write_bytes(b"known wheel")
            commit = "a" * 40
            manifest = root / "manifest.json"
            data = {"commit": commit, "wheel": {"filename": wheel.name, "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}}
            def save(): manifest.write_text(json.dumps(data), encoding="utf-8")
            save()
            self.assertEqual(validate(wheel, manifest, commit), data["wheel"]["sha256"])
            with self.assertRaises(ValueError): validate(wheel, manifest, "b" * 40)
            with self.assertRaises(ValueError): validate(wheel, manifest, "a" * 7)
            data["wheel"]["filename"] = "other.whl"
            save()
            with self.assertRaises(ValueError): validate(wheel, manifest, commit)
            data["wheel"]["filename"] = wheel.name
            save()
            wheel.write_bytes(b"modified wheel")
            with self.assertRaises(ValueError): validate(wheel, manifest, commit)
            data["wheel"]["sha256"] = "0" * 64
            save()
            with self.assertRaises(ValueError): validate(wheel, manifest, commit)


if __name__ == "__main__":
    unittest.main()
