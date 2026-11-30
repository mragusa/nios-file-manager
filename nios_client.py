"""Bounded, TLS-verified WAPI file operations using ibx-sdk session composition."""

from dataclasses import dataclass
import math
import os
from pathlib import Path, PurePosixPath
import re
import ssl
import tempfile
from urllib.parse import urlsplit

import certifi
import httpx
from ibx_sdk.nios.gift import Gift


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

    def disconnect(self) -> None:
        if self._gift.conn is not None:
            self._gift.conn.close()
            self._gift.conn = None
        self._gift.grid_ref = None

    def connect(self, username: str, password: str) -> GridInfo:
        self.disconnect()
        if not username or not password:
            raise NiosError("Username and password are required.")
        self._gift.conn = httpx.Client(
            auth=httpx.BasicAuth(username, password), verify=self._tls,
            timeout=self.timeout, follow_redirects=False, trust_env=False)
        try:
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
    def _status(response):
        if not 200 <= response.status_code < 300:
            raise NiosError(f"Appliance request failed (HTTP {response.status_code}).")

    def _json(self, method, resource, **kwargs):
        try:
            response = self._connection().request(
                method, f"{self._gift.url}/{resource}", **kwargs)
            self._status(response)
            if not response.content:
                return None
            data = response.json()
            if isinstance(data, dict) and any(k in data for k in ("Error", "error")):
                raise NiosError("Appliance reported a WAPI error.")
            return data
        except (httpx.HTTPError, ValueError):
            raise NiosError("Appliance request failed or returned invalid JSON.") from None

    def _fileop(self, function, payload):
        return self._json("POST", "fileop", params={"_function": function}, json=payload)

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
        if any(f.name == remote.name for f in self.list_files(str(remote.parent))):
            raise NiosError("Remote destination already exists; choose a new name.")
        try:
            with Path(local_path).open("rb") as source:
                url, token = self._transfer(self._fileop("uploadinit", {"filename": remote.name}))
                response = self._connection().post(
                    url, data={"name": remote.name},
                    files={"filedata": (remote.name, source, "application/octet-stream")})
                self._status(response)
                self._fileop("setfiledest", {"token": token, "type": "TFTP_FILE",
                                            "dest_path": str(remote), "extract": False})
        except (OSError, httpx.HTTPError):
            raise NiosError("Upload failed; check the source file and appliance connectivity.") from None

    def download(self, remote_path, local_path) -> None:
        _path(remote_path)
        raise UnsupportedOperation(
            "No supported retrieval operation has been verified for existing distribution files. "
            "No alternate protocol is used.")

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
                    self._status(response)
                    for chunk in response.iter_bytes():
                        out.write(chunk)
                out.flush()
                os.fsync(out.fileno())
            self._fileop("downloadcomplete", {"token": token})
            # link is atomic and refuses an existing destination, including symlinks.
            os.link(temporary, destination)
        except (OSError, httpx.HTTPError):
            raise NiosError("Download failed; no existing destination was overwritten.") from None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
