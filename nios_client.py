"""Bounded, TLS-verified WAPI file operations using ibx-sdk session composition."""

from dataclasses import dataclass
import base64
import ftplib
import logging
import math
import os
from pathlib import Path, PurePosixPath
import re
import ssl
import tempfile
from urllib.parse import quote, quote_plus, urlsplit

import certifi
import httpx
import tftpy
from ibx_sdk.nios.gift import Gift


class _TftpDiagnosticFilter(logging.Filter):
    def filter(self, record):
        # The library can log arbitrary peer error strings and packet contents.
        record.msg = "TFTP transport diagnostic (details suppressed)."
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True


for _module in (
    "TftpClient", "TftpContext", "TftpPacketFactory", "TftpPacketTypes",
    "TftpStates", "TftpShared",
):
    logging.getLogger("tftpy." + _module).addFilter(_TftpDiagnosticFilter())


class NiosError(Exception):
    """An operation failed; messages never include credentials or transfer tokens."""


class UnsupportedOperation(NiosError):
    """No verified WAPI operation exists for this action."""


@dataclass(frozen=True)
class GridInfo:
    name: str
    host: str
    wapi_version: str
    service_status: str


@dataclass(frozen=True)
class RemoteFile:
    name: str
    directory: str
    type: str
    last_modify: object
    ref: str

    @property
    def full_path(self) -> str:
        return str(PurePosixPath("/") / self.directory.lstrip("/") / self.name)


def _path(value: str) -> str:
    if (not isinstance(value, str) or not value.startswith("/")
            or "\\" in value or any(ord(c) < 32 for c in value)
            or any(p in (".", "..") for p in value.split("/"))
            or "%" in value or "?" in value or "#" in value):
        raise NiosError("Use an absolute POSIX path without traversal or URL escapes.")
    return str(PurePosixPath(value))


class NiosClient:
    def __init__(self, host: str, wapi_version: str = "2.13",
                 ca_bundle: str | None = None, timeout: float = 30.0,
                 insecure: bool = False):
        if not isinstance(insecure, bool):
            raise NiosError("Insecure mode must be an explicit boolean.")
        if insecure and ca_bundle is not None:
            raise NiosError("A CA bundle cannot be combined with insecure mode.")
        if not isinstance(host, str) or not host or any(c.isspace() for c in host):
            raise NiosError("Invalid appliance host.")
        if any(c in host for c in "/@?#\\") or not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", host):
            raise NiosError("Specify a hostname or IP address, not a URL.")
        try:
            parsed = httpx.URL("https://" + host)
            if not parsed.host or parsed.port == 0:
                raise ValueError
        except (ValueError, httpx.InvalidURL):
            raise NiosError("Invalid appliance host.") from None
        if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", wapi_version):
            raise NiosError("Invalid WAPI version.")
        if not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise NiosError("Timeout must be a finite positive number.")
        self.host = host
        self.wapi_version = wapi_version
        self.timeout = timeout
        self.insecure = insecure
        self.ca_bundle = ca_bundle or certifi.where()
        try:
            self._tls = False if insecure else ssl.create_default_context(cafile=self.ca_bundle)
        except (OSError, ssl.SSLError):
            raise NiosError("Unable to load trusted CA bundle.") from None
        self._gift = Gift(grid_mgr=host, wapi_ver=wapi_version,
                          ssl_verify=False if insecure else self.ca_bundle, timeout=timeout)
        self._origin = parsed
        self._secrets = ()

    def disconnect(self) -> None:
        self._secrets = ()
        if self._gift.conn is not None:
            self._gift.conn.close()
            self._gift.conn = None
        self._gift.grid_ref = None

    def connect(self, username: str, password: str) -> GridInfo:
        self.disconnect()
        if not username or not password:
            raise NiosError("Username and password are required.")
        self._secrets = (password, base64.b64encode(
            f"{username}:{password}".encode()).decode())
        try:
            self._gift.conn = httpx.Client(
                auth=httpx.BasicAuth(username, password), verify=self._tls,
                timeout=self.timeout, follow_redirects=False, trust_env=False)
            rows = self._json("GET", "grid", params={"_return_fields": "name,service_status"})
            if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
                raise NiosError("Malformed grid response.")
            grid = rows[0]
            if not isinstance(grid.get("name"), str) or not isinstance(grid.get("_ref"), str):
                raise NiosError("Malformed grid identity.")
            self._gift.grid_ref = grid["_ref"]
            status = grid.get("service_status", "Unknown")
            if not isinstance(status, str):
                status = "Unknown"
            return GridInfo(grid["name"], self.host, self.wapi_version, status)
        except Exception:
            self.disconnect()
            raise

    def _connection(self):
        if self._gift.conn is None:
            raise NiosError("Connect to an appliance first.")
        return self._gift.conn

    @staticmethod
    def _status(response, context="Appliance request", sensitive=()):
        if not 200 <= response.status_code < 300:
            detail = NiosClient._error_detail(response, sensitive)
            raise NiosError(f"{context} failed (HTTP {response.status_code}){detail}.")

    @staticmethod
    def _error_detail(response, sensitive):
        # Never display raw bodies, Error fields, traces, or arbitrary JSON values.
        if not response.is_stream_consumed or len(response.content) > 65536:
            return ""
        try:
            data = response.json()
        except ValueError:
            return ""
        if not isinstance(data, dict):
            return ""
        fields = []
        for key in ("code", "text"):
            value = data.get(key)
            if not isinstance(value, str):
                continue
            secrets = set()
            for secret in sensitive:
                if secret:
                    secrets.update((secret, quote(secret, safe=""), quote_plus(secret),
                                    base64.b64encode(secret.encode()).decode()))
            for secret in sorted(secrets, key=len, reverse=True):
                value = re.sub(re.escape(secret), "[redacted]", value, flags=re.IGNORECASE)
            value = re.sub(r"https?://[^\s<>\"']+", "[redacted URL]", value,
                           flags=re.IGNORECASE)
            value = re.sub(r"https?%3a%2f%2f[^\s<>\"']+", "[redacted URL]", value,
                           flags=re.IGNORECASE)
            value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", value)
            value = "".join(c for c in value if c.isprintable() or c.isspace())
            value = " ".join(value.split())[:240]
            fields.append(f"{key}={value}")
        return ": " + "; ".join(fields) if fields else ""

    def _json(self, method, resource, **kwargs):
        sensitive = self._secrets + tuple(kwargs.pop("_sensitive", ()))
        context = {"grid": "grid", "fileop": "fileop",
                   "tftpfiledir": "listing (tftpfiledir)"}.get(resource, "WAPI resource")
        response = None
        try:
            response = self._connection().request(
                method, f"{self._gift.url}/{resource}", **kwargs)
            self._status(response, context, sensitive)
            if not response.content:
                return None
            data = response.json()
            if isinstance(data, dict) and any(k in data for k in ("Error", "error")):
                raise NiosError(f"{context}: WAPI error (HTTP {response.status_code})"
                                f"{self._error_detail(response, sensitive)}.")
            return data
        except httpx.TimeoutException:
            raise NiosError(f"{context}: request timed out.") from None
        except httpx.HTTPError:
            raise NiosError(f"{context}: transport failure.") from None
        except ValueError:
            if response is None:
                raise NiosError(f"{context}: request could not be constructed.") from None
            raise NiosError(f"{context}: invalid JSON (HTTP {response.status_code}).") from None

    def _fileop(self, function, payload, sensitive=()):
        return self._json("POST", "fileop", params={"_function": function}, json=payload,
                          _sensitive=sensitive)

    def list_files(self, directory: str = "/") -> list[RemoteFile]:
        directory = _path(directory)
        params = {"directory": directory, "_return_fields": "name,directory,type,last_modify",
                  "_paging": "1", "_return_as_object": "1", "_max_results": "1000"}
        result = []
        seen = set()
        for _ in range(10000):
            data = self._json("GET", "tftpfiledir", params=params)
            page = None
            if isinstance(data, dict):
                page = data.get("next_page_id")
                data = data.get("result")
            if not isinstance(data, list):
                raise NiosError("Malformed file listing response.")
            for row in data:
                if not isinstance(row, dict) or not all(
                    isinstance(row.get(k), str) for k in ("name", "directory", "type", "_ref")
                ):
                    raise NiosError("Malformed file listing entry.")
                name = row["name"]
                if not name or "/" in name or name in (".", ".."):
                    raise NiosError("Invalid remote file name.")
                _path("/" + name)
                parent = _path("/" + row["directory"].lstrip("/"))
                result.append(RemoteFile(name, parent, row["type"],
                                         row.get("last_modify"), row["_ref"]))
            if page is None:
                return result
            if not isinstance(page, str) or not page or page in seen:
                raise NiosError("Invalid or repeated listing page token.")
            seen.add(page)
            params = {"_page_id": page}
        raise NiosError("Listing exceeded pagination safety limit.")

    def _transfer(self, data):
        if not isinstance(data, dict) or not all(
            isinstance(data.get(k), str) and data[k] for k in ("url", "token")
        ):
            raise NiosError("Malformed transfer response.")
        try:
            url = httpx.URL(data["url"])
            parts = urlsplit(data["url"])
            if (url.scheme != "https" or url.host != self._origin.host
                    or url.port != self._origin.port or parts.username is not None
                    or parts.password is not None or parts.fragment):
                raise ValueError
        except (ValueError, httpx.InvalidURL):
            raise NiosError("Refusing an unsafe or foreign transfer URL.") from None
        return url, data["token"]

    def upload(self, local_path, remote_path: str) -> None:
        remote = PurePosixPath(_path(remote_path))
        if str(remote) == "/":
            raise NiosError("A destination file name is required.")
        if not Path(local_path).is_file():
            raise NiosError("Upload source must be a regular file.")
        phase = "preflight"
        sensitive = self._secrets
        try:
            if any(f.name == remote.name for f in self.list_files(str(remote.parent))):
                raise NiosError("Remote destination already exists; choose a new name.")
            with Path(local_path).open("rb") as source:
                phase = "uploadinit"
                url, token = self._transfer(self._fileop("uploadinit", {"filename": remote.name}))
                sensitive = self._secrets + (str(url), token)
                phase = "multipart transfer"
                response = self._connection().post(
                    url, data={"name": remote.name},
                    files={"filedata": (remote.name, source, "application/octet-stream")})
                self._status(response, "transfer", sensitive)
                phase = "setfiledest"
                self._fileop("setfiledest", {"token": token, "type": "TFTP_FILE",
                                            "dest_path": str(remote), "extract": False},
                             sensitive=sensitive)
        except NiosError as exc:
            raise NiosError(f"Upload {phase}: {exc}") from None
        except httpx.TimeoutException:
            raise NiosError(f"Upload {phase}: request timed out.") from None
        except httpx.HTTPError:
            raise NiosError(f"Upload {phase}: transport failure.") from None
        except OSError:
            raise NiosError(f"Upload {phase}: source file could not be read.") from None

    def download(self, remote_path, local_path, protocol="http") -> None:
        """Download anonymously on the selected protocol's standard port."""
        if protocol not in ("http", "ftp", "tftp"):
            raise NiosError("Download protocol must be http, ftp, or tftp.")
        remote = _path(remote_path)
        if remote == "/":
            raise NiosError("A source file name is required.")
        if protocol == "tftp" and ":" in self._origin.host:
            raise NiosError("TFTP supports IPv4 hosts only; IPv6 is not supported.")
        destination = Path(local_path)
        if os.path.lexists(destination):
            raise NiosError("Local destination already exists; choose a new name.")
        # Never inherit WAPI authentication, cookies, ports, or proxy configuration.
        url = httpx.URL(scheme="http", host=self._origin.host).copy_with(path=remote)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                    dir=destination.parent, prefix=".nios-", delete=False) as out:
                temporary = Path(out.name)
                if protocol == "http":
                    with httpx.Client(auth=None, cookies=None, trust_env=False,
                                      follow_redirects=False, timeout=self.timeout) as client:
                        with client.stream("GET", url) as response:
                            if not 200 <= response.status_code < 300:
                                raise NiosError(
                                    f"HTTP file download failed (HTTP {response.status_code}).")
                            for chunk in response.iter_bytes():
                                out.write(chunk)
                elif protocol == "ftp":
                    ftp = ftplib.FTP()
                    try:
                        ftp.connect(self._origin.host, 21, timeout=self.timeout)
                        ftp.login()
                        ftp.set_pasv(True)
                        ftp.retrbinary("RETR " + remote.lstrip("/"), out.write)
                    finally:
                        ftp.close()
                else:
                    # 0.8.7 preserves caller-supplied file objects. A duplicate
                    # descriptor also keeps our fsync handle valid if it closes one.
                    with os.fdopen(os.dup(out.fileno()), "wb") as transfer:
                        tftpy.TftpClient(self._origin.host, port=69).download(
                            remote.lstrip("/"), transfer,
                            timeout=min(self.timeout, 5), retries=3)
                out.flush()
                os.fsync(out.fileno())
            # Atomic publication refuses even a destination created during transfer.
            os.link(temporary, destination)
        except (httpx.TimeoutException, TimeoutError, tftpy.TftpTimeout):
            raise NiosError(f"{protocol.upper()} file download timed out.") from None
        except (OSError, httpx.HTTPError, ftplib.Error, tftpy.TftpException):
            raise NiosError(
                f"{protocol.upper()} file download failed; "
                "no existing destination was overwritten.") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def download_artifact(self, kind, local_path, member=None, log_type="SYSLOG") -> None:
        destination = Path(local_path)
        if os.path.lexists(destination):
            raise NiosError("Local destination already exists; choose a new name.")
        if kind == "backup":
            function, payload = "getgriddata", {"type": "BACKUP"}
        elif kind in ("logs", "support"):
            if not isinstance(member, str) or not member.strip():
                raise NiosError("A member is required for logs and support bundles.")
            if kind == "logs":
                if log_type not in ("SYSLOG", "AUDITLOG", "MSMGMTLOG", "DELTALOG",
                                    "OUTBOUND", "PTOPLOG", "DISCOVERY_CSV_ERRLOG"):
                    raise NiosError("Unsupported log type.")
                function, payload = "get_log_files", {
                    "member": member, "log_type": log_type, "include_rotated": False}
            else:
                function, payload = "get_support_bundle", {"member": member, **{
                    k: False for k in ("cached_zone_data", "core_files", "log_files",
                                       "nm_snmp_logs", "recursive_cache_file", "rotate_log_files")}}
        else:
            raise UnsupportedOperation("Supported artifact kinds: backup, logs, support.")
        url, token = self._transfer(self._fileop(function, payload))
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".nios-", delete=False) as out:
                temporary = Path(out.name)
                with self._connection().stream("GET", url) as response:
                    self._status(response, "artifact transfer", self._secrets + (str(url), token))
                    for chunk in response.iter_bytes():
                        out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            self._fileop("downloadcomplete", {"token": token}, sensitive=(str(url), token))
            # link is atomic and refuses an existing destination, including symlinks.
            os.link(temporary, destination)
        except (OSError, httpx.HTTPError):
            raise NiosError("Download failed; no existing destination was overwritten.") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
