"""Explicitly opted-in lab writes; never run against production."""

import hashlib
import os
from pathlib import Path
import unittest
from uuid import uuid4

from nios_client import NiosClient, UnsupportedOperation


@unittest.skipUnless(os.environ.get("NIOS_LIVE_TEST") == "1", "Lab writes require explicit opt-in.")
class LiveLabTests(unittest.TestCase):
    def test_fixture_upload_listing_and_cleanup(self):
        fixture = Path(__file__).resolve().parents[1] / "test.zip"
        self.assertTrue(fixture.is_file(), "Project test.zip is required.")
        password = os.environ.get("NIOS_PASSWORD")
        self.assertTrue(password, "Supply NIOS_PASSWORD securely.")
        with fixture.open("rb") as source:
            original_hash = hashlib.file_digest(source, "sha256").hexdigest()
        client = NiosClient(
            os.environ["NIOS_HOST"],
            wapi_version=os.environ.get("NIOS_WAPI_VERSION", "2.13"),
            ca_bundle=os.environ.get("NIOS_CA_BUNDLE"),
            insecure=os.environ.get("NIOS_INSECURE") == "1",
        )
        remote_name = f"nios-file-manager-test-{uuid4().hex}.zip"
        remote_path = "/" + remote_name
        try:
            client.connect(os.environ.get("NIOS_USERNAME", "admin"), password)
            self.assertFalse(any(f.name == remote_name for f in client.list_files("/")))
            try:
                client.upload(fixture, remote_path)
                matches = [f for f in client.list_files("/") if f.name == remote_name]
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0].type, "FILE")
                # This is a capability assertion, NOT a successful byte-download test.
                with self.assertRaises(UnsupportedOperation):
                    client.download(remote_path, fixture.with_name("test-downloaded.zip"))
            finally:
                # Only this test's UUID-named file is eligible for removal, even if
                # an upload timed out after the appliance accepted its final stage.
                try:
                    for entry in client.list_files("/"):
                        if entry.name == remote_name and entry.full_path == remote_path:
                            if not entry.ref.startswith("tftpfiledir/"):
                                self.fail(f"Unexpected cleanup reference for {remote_path}")
                            client._json("DELETE", entry.ref)
                    self.assertFalse(
                        any(f.name == remote_name for f in client.list_files("/")),
                        f"Manual cleanup required: {remote_path}",
                    )
                except Exception:
                    self.fail(f"Could not verify lab cleanup; inspect only {remote_path}.")
        finally:
            client.disconnect()
        with fixture.open("rb") as source:
            self.assertEqual(hashlib.file_digest(source, "sha256").hexdigest(), original_hash)


if __name__ == "__main__":
    unittest.main()
