import json
import base64
import ftplib
import io
import logging
from pathlib import Path
import ssl
import tempfile
import unittest
from urllib.parse import quote
from unittest.mock import patch

import httpx
import tftpy

from nios_client import NiosClient, NiosError


class ClientTests(unittest.TestCase):
    def test_tftp_transport_logs_do_not_expose_peer_payloads(self):
        for name in ("TftpContext", "TftpPacketFactory"):
            logger = logging.getLogger("tftpy." + name)
            record = logger.makeRecord(
                logger.name, logging.WARNING, __file__, 0,
                "private peer payload %s", ("private-value",), None,
            )
            record.exc_text = "private cached exception"
            self.assertTrue(logger.filter(record))
            self.assertNotIn("private", record.getMessage())
            self.assertIsNone(record.exc_text)

    def test_anonymous_download_transports(self):
        payload = b"\x00\xff\r\nbinary"
        for protocol in ("ftp", "tftp"):
            for timeout in (2, 30):
                with self.subTest(protocol=protocol, timeout=timeout), \
                        tempfile.TemporaryDirectory() as directory, \
                        patch("nios_client.ftplib.FTP") as ftp, \
                        patch("nios_client.tftpy.TftpClient") as tftp, \
                        patch("nios_client.httpx.Client") as http:
                    client = NiosClient("grid.example:8443", timeout=timeout)
                    client._secrets = ("application-password",)
                    handles = []
                    def write_ftp(command, callback):
                        handles.append(callback.__wrapped__.__self__)
                        callback(payload)
                    def write_tftp(filename, output, **kwargs):
                        handles.append(output)
                        output.write(payload)
                        # Also support a library closing a supplied file object.
                        output.close()
                    ftp.return_value.retrbinary.side_effect = write_ftp
                    tftp.return_value.download.side_effect = write_tftp
                    destination = Path(directory) / "file"
                    client.download("/nested/file", destination, protocol=protocol)
                    self.assertEqual(destination.read_bytes(), payload)
                    self.assertEqual(destination.stat().st_mode & 0o777, 0o600)
                    self.assertTrue(all(handle.closed for handle in handles))
                    self.assertEqual(list(Path(directory).iterdir()), [destination])
                    http.assert_not_called()
                    if protocol == "ftp":
                        ftp.return_value.connect.assert_called_once_with(
                            "grid.example", 21, timeout=timeout)
                        ftp.return_value.login.assert_called_once_with()
                        ftp.return_value.set_pasv.assert_called_once_with(True)
                        self.assertEqual(ftp.return_value.retrbinary.call_args.args[0],
                                         "RETR nested/file")
                        ftp.return_value.close.assert_called_once_with()
                        tftp.assert_not_called()
                    else:
                        tftp.assert_called_once_with("grid.example", port=69)
                        self.assertEqual(tftp.return_value.download.call_args.args[0],
                                         "nested/file")
                        self.assertEqual(tftp.return_value.download.call_args.kwargs,
                                         {"timeout": min(timeout, 5), "retries": 3})
                        ftp.assert_not_called()

    def test_anonymous_download_failure_cleanup(self):
        for protocol, error in (("ftp", ftplib.error_perm("secret peer text")),
                                ("ftp", TimeoutError("secret")),
                                ("tftp", tftpy.TftpException("secret peer text")),
                                ("tftp", tftpy.TftpTimeout("secret"))):
            with self.subTest(protocol=protocol, error=type(error)), \
                    tempfile.TemporaryDirectory() as directory, \
                    patch("nios_client.ftplib.FTP") as ftp, \
                    patch("nios_client.tftpy.TftpClient") as tftp, \
                    patch("nios_client.httpx.Client") as http:
                handles = []
                def fail_ftp(command, callback):
                    handles.append(callback.__wrapped__.__self__)
                    callback(b"partial")
                    raise error
                def fail_tftp(filename, output, **kwargs):
                    handles.append(output)
                    output.write(b"partial")
                    raise error
                ftp.return_value.retrbinary.side_effect = fail_ftp
                tftp.return_value.download.side_effect = fail_tftp
                with self.assertRaises(NiosError) as raised:
                    NiosClient("grid.example").download(
                        "/file", Path(directory) / "file", protocol=protocol)
                self.assertNotIn("secret", str(raised.exception))
                self.assertEqual(list(Path(directory).iterdir()), [])
                self.assertTrue(all(handle.closed for handle in handles))
                http.assert_not_called()
                if protocol == "ftp":
                    ftp.return_value.close.assert_called_once_with()
                    tftp.assert_not_called()
                else:
                    ftp.assert_not_called()

    def test_download_protocol_preflight(self):
        with tempfile.TemporaryDirectory() as directory, \
                patch("nios_client.ftplib.FTP") as ftp, \
                patch("nios_client.tftpy.TftpClient") as tftp, \
                patch("nios_client.tempfile.NamedTemporaryFile") as temporary:
            destination = Path(directory) / "existing"
            destination.write_bytes(b"keep")
            for protocol in ("ftp", "tftp", "FTP", "https", None):
                with self.assertRaises(NiosError):
                    NiosClient("grid.example").download(
                        "/file", destination, protocol=protocol)
            with self.assertRaisesRegex(NiosError, "IPv6"):
                NiosClient("[::1]:8443").download(
                    "/file", Path(directory) / "new", protocol="tftp")
            ftp.assert_not_called()
            tftp.assert_not_called()
            temporary.assert_not_called()
            self.assertEqual(destination.read_bytes(), b"keep")

    def test_installed_tftpy_preserves_caller_file_object(self):
        from tftpy.TftpContexts import TftpContextClientDownload
        output = io.BytesIO()
        with patch("tftpy.TftpContexts.socket.socket"), \
                patch("tftpy.TftpContexts.socket.gethostbyname", return_value="127.0.0.1"):
            context = TftpContextClientDownload(
                "grid.example", 69, "file", output, {}, None, 2, retries=3)
            context.end()
        self.assertFalse(output.closed)
        output.close()

    def client(self, handler):
        client = NiosClient("grid.example")
        client._gift.conn = httpx.Client(
            transport=httpx.MockTransport(handler), auth=("user", "password"),
            follow_redirects=False)
        self.addCleanup(client.disconnect)
        return client

    def test_tls_and_inputs(self):
        client = NiosClient("grid.example")
        self.assertEqual(client._tls.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(client._tls.check_hostname)
        self.assertIsInstance(client._gift.ssl_verify, str)
        for host in ("https://grid.example", "user:pass@grid.example", "grid.example/a", ""):
            with self.assertRaises(NiosError):
                NiosClient(host)

    def test_connect_and_close(self):
        transport = httpx.MockTransport(lambda r: httpx.Response(
            200, json=[{"name": "Grid", "_ref": "grid/ref"}]))
        original = httpx.Client
        with patch("nios_client.httpx.Client", side_effect=lambda **kw: original(
                transport=transport, **kw)):
            client = NiosClient("grid.example")
            self.assertEqual(client.connect("user", "password").name, "Grid")
            conn = client._gift.conn
            client.disconnect()
            self.assertTrue(conn.is_closed)
            self.assertEqual(client._secrets, ())

    def test_grid_service_status(self):
        for status in ("RUNNING", None):
            client = NiosClient("grid.example")
            row = {"name": "Grid", "_ref": "grid/ref"}
            if status is not None:
                row["service_status"] = status
            client._json = lambda *a, **kw: [row]
            with patch("nios_client.httpx.Client"):
                self.assertEqual(client.connect("user", "password").service_status,
                                 status if status is not None else "Unknown")
                client.disconnect()

    def test_explicit_insecure_mode(self):
        client = NiosClient("grid.example", insecure=True)
        self.assertTrue(client.insecure)
        self.assertIs(client._tls, False)
        self.assertIs(client._gift.ssl_verify, False)
        with patch("nios_client.httpx.Client") as factory:
            client._json = lambda *a, **kw: [{"name": "Grid", "_ref": "grid/ref"}]
            client.connect("user", "password")
            self.assertIs(factory.call_args.kwargs["verify"], False)
            client.disconnect()
        with self.assertRaises(NiosError):
            NiosClient("grid.example", ca_bundle="custom.pem", insecure=True)
        with self.assertRaises(NiosError):
            NiosClient("grid.example", insecure="true")

    def test_pagination(self):
        calls = []
        def handler(request):
            calls.append(request)
            row = {"name": "one", "directory": "/", "type": "FILE",
                   "_ref": "tftpfiledir/a", "last_modify": 1}
            return httpx.Response(200, json=(
                {"result": [row], "next_page_id": "next"} if len(calls) == 1
                else {"result": []}))
        client = self.client(handler)
        self.assertEqual(client.list_files()[0].full_path, "/one")
        self.assertEqual(calls[0].url.params["_return_fields"],
                         "name,directory,type,last_modify")
        self.assertEqual(calls[1].url.params["_page_id"], "next")

    def test_bad_listing_and_paths(self):
        for body in ({}, {"Error": "secret"}, {"result": [{}]},
                     {"result": [], "next_page_id": 3}):
            client = self.client(lambda r, b=body: httpx.Response(200, json=b))
            with self.assertRaises(NiosError):
                client.list_files()
        client = self.client(lambda r: self.fail("No request expected"))
        for path in ("/../x", "/a/./b", "/%2e%2e/x", "relative", "/a\\b"):
            with self.assertRaises(NiosError):
                client.list_files(path)
        for path in ("/../x", "/%2f/x", "/a?b", "/a#b", "relative", "/"):
            with self.assertRaises(NiosError):
                client.download(path, "local")

    def download_transport(self, handler):
        original = httpx.Client
        return patch("nios_client.httpx.Client", side_effect=lambda **kw: original(
            transport=httpx.MockTransport(handler), **kw))

    def test_http_download_isolated_and_byte_identical(self):
        client = self.client(lambda r: self.fail("WAPI must not be used"))
        client._gift.conn.cookies.set("session", "private")
        client._gift.conn.headers["X-WAPI-Token"] = "private"
        client._origin = httpx.URL("https://grid.example:8443")
        calls = []
        content = bytes(range(256)) * 300
        def handler(request):
            calls.append(request)
            self.assertEqual(str(request.url), "http://grid.example/nested/a%20b.cap")
            for header in ("authorization", "cookie", "x-wapi-token"):
                self.assertNotIn(header, request.headers)
            return httpx.Response(200, content=content)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "capture"
            with self.download_transport(handler) as factory:
                client.download("/nested/a b.cap", target)
            self.assertEqual(target.read_bytes(), content)
            self.assertEqual(target.stat().st_mode & 0o777, 0o600)
            self.assertEqual(list(Path(directory).iterdir()), [target])
            self.assertEqual(factory.call_args.kwargs, {
                "auth": None, "cookies": None, "trust_env": False,
                "follow_redirects": False, "timeout": client.timeout})
        self.assertEqual(len(calls), 1)

    def test_http_download_status_and_redirect_cleanup(self):
        client = self.client(lambda r: self.fail("WAPI must not be used"))
        for status in (302, 401, 404, 500):
            calls = []
            def handler(request):
                calls.append(request)
                return httpx.Response(status, text="<html>private body</html>",
                                      headers={"location": "http://foreign.example/"})
            with self.subTest(status=status), tempfile.TemporaryDirectory() as directory:
                with self.download_transport(handler):
                    with self.assertRaisesRegex(NiosError, str(status)) as caught:
                        client.download("/test.cap", Path(directory) / "out")
                self.assertNotIn("private body", str(caught.exception))
                self.assertEqual(len(calls), 1)
                self.assertEqual(list(Path(directory).iterdir()), [])

    def test_http_download_partial_failure_cleanup(self):
        class BrokenStream(httpx.SyncByteStream):
            def __iter__(self):
                yield b"partial"
                raise httpx.ReadError("private transport detail")
        client = self.client(lambda r: self.fail("WAPI must not be used"))
        with tempfile.TemporaryDirectory() as directory:
            with self.download_transport(lambda r: httpx.Response(200, stream=BrokenStream())):
                with self.assertRaises(NiosError) as caught:
                    client.download("/test.cap", Path(directory) / "out")
            self.assertNotIn("private transport detail", str(caught.exception))
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_http_download_refuses_existing_and_symlink(self):
        client = self.client(lambda r: self.fail("No request expected"))
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.write_bytes(b"original")
            link = Path(directory) / "link"
            link.symlink_to(source)
            broken = Path(directory) / "broken"
            broken.symlink_to(Path(directory) / "absent")
            with patch("nios_client.httpx.Client") as factory:
                for destination in (source, link, broken):
                    with self.assertRaises(NiosError):
                        client.download("/test.cap", destination)
                with self.assertRaises(NiosError):
                    client.download("/test.cap", Path(directory) / "missing" / "out")
                factory.assert_not_called()
            self.assertEqual(source.read_bytes(), b"original")

    def test_http_download_without_wapi_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "out"
            with self.download_transport(lambda r: httpx.Response(200, content=b"public")):
                NiosClient("grid.example").download("/test.cap", target)
            self.assertEqual(target.read_bytes(), b"public")

    def test_http_download_publication_does_not_overwrite_racing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "out"
            def handler(request):
                target.write_bytes(b"concurrent file")
                return httpx.Response(200, content=b"download")
            with self.download_transport(handler):
                with self.assertRaises(NiosError):
                    NiosClient("grid.example").download("/test.cap", target)
            self.assertEqual(target.read_bytes(), b"concurrent file")
            self.assertEqual(list(Path(directory).iterdir()), [target])

    def test_upload_sequence(self):
        calls = []
        def handler(request):
            calls.append(request)
            if request.method == "GET":
                return httpx.Response(200, json=[])
            function = request.url.params.get("_function")
            if function == "uploadinit":
                return httpx.Response(200, json={
                    "url": "https://grid.example/transfer", "token": "private"})
            if function == "setfiledest":
                payload = json.loads(request.content)
                self.assertEqual(payload, {"token": "private", "type": "TFTP_FILE",
                                           "dest_path": "/file", "extract": False})
            else:
                self.assertIn(b'name="filedata"', request.content)
                self.assertIn(b'name="name"', request.content)
            return httpx.Response(200, json={})
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.write_bytes(b"contents")
            self.client(handler).upload(source, "/file")
        self.assertEqual(len(calls), 4)

    def test_upload_rejects_non_file_before_requests(self):
        client = self.client(lambda r: self.fail("No request expected"))
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(NiosError):
                client.upload(directory, "/file")
            with self.assertRaises(NiosError):
                client.upload(Path(directory) / "missing", "/file")

    def test_foreign_upload_never_sent(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json=[] if request.method == "GET" else {
                "url": "https://foreign.example/upload", "token": "private"})
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.write_bytes(b"data")
            with self.assertRaises(NiosError):
                self.client(handler).upload(source, "/file")
        self.assertEqual(len(calls), 2)

    def test_artifact_complete_and_no_overwrite(self):
        functions = []
        def handler(request):
            if request.method == "GET":
                return httpx.Response(200, content=b"binary\x00data")
            function = request.url.params["_function"]
            functions.append(function)
            return httpx.Response(200, json=(
                {"url": "https://grid.example/download", "token": "private"}
                if function != "downloadcomplete" else {}))
        client = self.client(handler)
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "backup"
            client.download_artifact("backup", target)
            self.assertEqual(target.read_bytes(), b"binary\x00data")
            with self.assertRaises(NiosError):
                client.download_artifact("backup", target)
            self.assertEqual(list(Path(directory).iterdir()), [target])
        self.assertEqual(functions, ["getgriddata", "downloadcomplete"])

    def test_artifact_failure_removes_partial(self):
        def handler(request):
            if request.method == "GET":
                return httpx.Response(302, headers={"location": "https://foreign.example"})
            return httpx.Response(200, json={
                "url": "https://grid.example/download", "token": "private"})
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(NiosError):
                self.client(handler).download_artifact("backup", Path(directory) / "out")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_transfer_url_validation(self):
        client = NiosClient("grid.example")
        for url in ("http://grid.example/a", "https://user:pass@grid.example/a",
                    "https://grid.example:444/a", "https://other.example/a"):
            with self.assertRaises(NiosError):
                client._transfer({"url": url, "token": "private"})

    def test_http_failure_status(self):
        for status in (401, 500):
            with self.subTest(status=status):
                client = self.client(lambda r: httpx.Response(status, json={}))
                with self.assertRaisesRegex(NiosError, str(status)):
                    client.list_files()

    def test_malformed_connect_closes_connection(self):
        original = httpx.Client
        connections = []
        def factory(**kwargs):
            connection = original(transport=httpx.MockTransport(
                lambda r: httpx.Response(200, json={"unexpected": "shape"})), **kwargs)
            connections.append(connection)
            return connection
        with patch("nios_client.httpx.Client", side_effect=factory):
            client = NiosClient("grid.example")
            with self.assertRaises(NiosError):
                client.connect("user", "password")
        self.assertTrue(connections[0].is_closed)
        self.assertIsNone(client._gift.conn)
        self.assertEqual(client._secrets, ())

    def test_upload_failure_does_not_finalize(self):
        functions = []
        def handler(request):
            if request.method == "GET":
                return httpx.Response(200, json=[])
            function = request.url.params.get("_function")
            if function:
                functions.append(function)
                return httpx.Response(200, json={
                    "url": "https://grid.example/upload", "token": "private"})
            return httpx.Response(500)
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            source.write_bytes(b"data")
            with self.assertRaises(NiosError):
                self.client(handler).upload(source, "/file")
        self.assertEqual(functions, ["uploadinit"])

    def test_upload_diagnostic_phases(self):
        phases = ("preflight", "uploadinit", "multipart transfer", "setfiledest")
        for failed, phase in enumerate(phases):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as directory:
                calls = []
                def handler(request):
                    calls.append(request)
                    if len(calls) == failed + 1:
                        return httpx.Response(400, json={
                            "code": "Client.Ibap", "text": "Invalid argument",
                            "Error": "never expose this", "trace": "private trace"})
                    if request.method == "GET":
                        return httpx.Response(200, json=[])
                    return httpx.Response(200, json={
                        "url": "https://grid.example/transfer", "token": "private"})
                source = Path(directory) / "capture.cap"
                source.write_bytes(b"test")
                with self.assertRaises(NiosError) as caught:
                    self.client(handler).upload(source, "/capture.cap")
                message = str(caught.exception)
                for expected in (phase, "400", "Client.Ibap", "Invalid argument"):
                    self.assertIn(expected, message)
                self.assertNotIn("never expose", message)
                self.assertNotIn("private trace", message)
                self.assertEqual(len(calls), failed + 1)

    def test_safe_response_diagnostics(self):
        password = "pass word/&"
        token = "transfer token/&"
        url = "https://grid.example/private/path?token=secret"
        sensitive = (password, token, url, "dXNlcjpwYXNzd29yZA==")
        variants = [v for secret in sensitive for v in (
            secret, quote(secret, safe=""), base64.b64encode(secret.encode()).decode())]
        response = httpx.Response(400, json={
            "code": " ".join(variants),
            "text": "\x1b[31m" + " ".join(variants) + "\n" + "x" * 1000,
            "Error": "ignored"})
        with self.assertRaises(NiosError) as caught:
            NiosClient._status(response, sensitive=sensitive)
        message = str(caught.exception)
        for value in variants:
            self.assertNotIn(value, message)
        self.assertNotIn("\x1b", message)
        self.assertNotIn("\n", message)
        self.assertLess(len(message), 600)
        with self.assertRaisesRegex(NiosError, r"HTTP 400") as caught:
            NiosClient._status(httpx.Response(400, text="<html>private body</html>"))
        self.assertNotIn("private body", str(caught.exception))
        client = self.client(lambda r: httpx.Response(200, text="not JSON"))
        with self.assertRaisesRegex(NiosError, r"listing.*invalid JSON.*200"):
            client.list_files()

    def test_transport_diagnostics_do_not_echo_exception(self):
        for error, expected in ((httpx.ReadTimeout, "timed out"),
                                (httpx.ConnectError, "transport failure")):
            def handler(request):
                raise error("https://grid.example/private?token=secret", request=request)
            with self.assertRaisesRegex(NiosError, expected) as caught:
                self.client(handler).list_files()
            self.assertNotIn("secret", str(caught.exception))

    def test_request_value_error_does_not_mask_original_failure(self):
        def handler(request):
            raise ValueError("private request detail")
        with self.assertRaisesRegex(NiosError, "request could not be constructed") as caught:
            self.client(handler).list_files()
        self.assertNotIn("private request detail", str(caught.exception))

    def test_repeated_pagination_token_fails(self):
        calls = []
        def handler(request):
            calls.append(request)
            return httpx.Response(200, json={"result": [], "next_page_id": "repeat"})
        with self.assertRaisesRegex(NiosError, "repeated"):
            self.client(handler).list_files()
        self.assertEqual(len(calls), 2)

    def test_log_and_support_payloads(self):
        for kind, function, payload in (
            ("logs", "get_log_files", {"member": "member.example", "log_type": "SYSLOG",
                                      "include_rotated": False}),
            ("support", "get_support_bundle", {
                "member": "member.example", "cached_zone_data": False, "core_files": False,
                "log_files": False, "nm_snmp_logs": False, "recursive_cache_file": False,
                "rotate_log_files": False}),
        ):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                requests = []
                def handler(request):
                    requests.append(request)
                    if request.method == "GET":
                        return httpx.Response(200, content=b"artifact")
                    return httpx.Response(200, json={
                        "url": "https://grid.example/download", "token": "private"})
                self.client(handler).download_artifact(
                    kind, Path(directory) / "out", member="member.example")
                self.assertEqual(requests[0].url.params["_function"], function)
                self.assertEqual(json.loads(requests[0].content), payload)
                client = self.client(lambda r: self.fail("No request expected"))
                with self.assertRaisesRegex(NiosError, "member"):
                    client.download_artifact(kind, Path(directory) / "missing-member")

    def test_downloadcomplete_failure_cleans_temporary(self):
        functions = []
        def handler(request):
            if request.method == "GET":
                return httpx.Response(200, content=b"artifact")
            function = request.url.params["_function"]
            functions.append(function)
            if function == "downloadcomplete":
                return httpx.Response(500)
            return httpx.Response(200, json={
                "url": "https://grid.example/download", "token": "private"})
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "out"
            with self.assertRaises(NiosError):
                self.client(handler).download_artifact("backup", destination)
            self.assertFalse(destination.exists())
            self.assertEqual(list(Path(directory).iterdir()), [])
        self.assertEqual(functions, ["getgriddata", "downloadcomplete"])


if __name__ == "__main__":
    unittest.main()
