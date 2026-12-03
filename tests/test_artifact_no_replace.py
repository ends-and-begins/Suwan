"""Publishing a complete artifact must preserve existing files on every platform."""

import ctypes
import errno
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, patch

from suwan.adapters import artifacts


class ArtifactNoReplaceTest(TestCase):
    def test_platform_without_hard_links_uses_atomic_rename(self):
        source, destination = Path("temp"), Path("report")
        with patch.object(artifacts, "os", SimpleNamespace(name="posix")), \
                patch.object(artifacts, "_rename_no_replace") as rename:
            artifacts._publish_no_replace(source, destination)
        rename.assert_called_once_with(source, destination)

    def test_native_rename_preserves_collision_error(self):
        source, destination = Path("temp"), Path("report")

        def existing_target(*args):
            ctypes.set_errno(errno.EEXIST)
            return -1

        library = SimpleNamespace(renameat2=Mock(side_effect=existing_target))
        with patch.object(ctypes, "CDLL", return_value=library), self.assertRaises(FileExistsError) as caught:
            artifacts._rename_no_replace(source, destination)
        self.assertEqual((caught.exception.filename, caught.exception.filename2), (source, destination))

    def test_unavailable_atomic_api_fails_with_a_filesystem_error(self):
        with patch.object(ctypes, "CDLL", return_value=object()), self.assertRaises(OSError) as caught:
            artifacts._rename_no_replace(Path("temp"), Path("report"))
        self.assertEqual(caught.exception.errno, errno.ENOTSUP)

    def test_concurrent_destination_is_preserved_for_stable_artifact(self):
        with TemporaryDirectory() as directory:
            destination = Path(directory) / "report.md"
            publish = artifacts._publish_no_replace

            def insert_then_publish(source, target):
                target.write_bytes(b"existing")
                publish(source, target)

            with patch.object(artifacts, "_publish_no_replace", side_effect=insert_then_publish):
                with self.assertRaises(FileExistsError):
                    artifacts.publish_artifact(destination, b"replacement")
            self.assertEqual(destination.read_bytes(), b"existing")
            self.assertEqual(list(Path(directory).iterdir()), [destination])

    def test_hard_link_publication_stays_successful_when_stage_unlink_fails(self):
        with TemporaryDirectory() as directory:
            source, destination = (Path(directory) / name for name in ("staged", "report"))
            source.write_bytes(b"complete report")
            with patch.object(artifacts, "os", SimpleNamespace(name="posix", link=os.link)), \
                    patch.object(Path, "unlink", side_effect=OSError("fixture stage cleanup interrupted")):
                artifacts._publish_no_replace(source, destination)
            self.assertEqual(destination.read_bytes(), b"complete report")
            self.assertEqual(source.read_bytes(), b"complete report")
