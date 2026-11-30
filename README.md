# NIOS File Manager

A command-driven **Textual TUI** for Infoblox **NIOS**. Use **WAPI over HTTPS**
to browse the Grid's file-distribution directory, upload files, and request
generated artifacts. Download existing distribution files through the appliance's
**unauthenticated HTTP File Distribution** service.

## Features and limitations

- Selectable remote file table with directory navigation.
- Connected Grid information in the upper-right panel; command input and
  activity below it.
- Masked password prompt, configurable WAPI version, verified TLS by default,
  and an explicit insecure option for approved lab testing.
- Background network operations keep the interface responsive.
- Streaming uploads, HTTP file downloads, and generated WAPI downloads; bounded request timeouts,
  pagination, error reporting, and refusal to overwrite existing destinations.
- No archive extraction, file deletion command, service reconfiguration, or
  credential persistence.

**Transport distinction:** existing-file `/download` requests use HTTP File
Distribution, not WAPI. The reviewed WAPI reference and lab appliance's exposed
`fileop` schema do not establish retrieval of arbitrary distribution-file contents.
Generated WAPI downloads remain a separate HTTPS workflow. HTTP traffic is
unencrypted; use this feature only on an appropriate trusted network.

## Requirements and installation

- Python **3.14+**, matching `pyproject.toml` and `.python-version`.
- HTTPS reachability to the Grid Manager and permission to use WAPI and the
  requested file operations.
- For existing-file downloads: HTTP File Distribution enabled on the appliance,
  TCP port 80 reachable from the client, and appliance ACLs permitting access.
  The HTTP service uses the connected host's address; no separate member or
  distribution-port setting is currently exposed.
- A compatible appliance/WAPI release. The default WAPI version is **2.13**;
  configure another supported version when connecting. Compatibility with all
  NIOS releases has not been established.
- A trusted certificate/CA bundle if the appliance certificate is not trusted
  by the bundled public CA store.

With [uv](https://docs.astral.sh/uv/) installed, from the project directory:

```sh
uv sync
uv run python main.py
```

This repository is a source-run application, not an installable package: it does
not declare a build backend. Do not use `pip install .`. If using an existing
virtual environment with the dependencies already installed, run
`.venv/bin/python main.py` directly.

The project uses `ibx-sdk==0.7.7`, Textual, and HTTPX. The backend composes a
bounded HTTPX session with the SDK's `Gift` configuration, avoiding the installed
SDK's insecure TLS defaults and buffering upload helper.

## Layout and keyboard use

The left pane shows entries in the current remote directory. The upper-right
pane identifies the connected Grid, appliance, WAPI version, and reported service
status. The lower-right area contains activity and command entry.

- **Tab / Shift+Tab:** move focus between controls.
- **Up / Down:** select a file-table row.
- **Enter on a directory:** open it.
- **Ctrl+L:** focus command entry.
- **Up / Down in command entry:** recall earlier commands, move forward through
  history, and restore the draft that was present before browsing history.
- **d:** toggle theme when the command field is not consuming text.

Use a terminal at least 80 columns by 24 rows. Shell-style quoting supports paths
containing spaces. Commands are interpreted by the application, not a shell.
History keeps up to 100 recognized commands in memory only, collapsing consecutive
duplicates. Masked password-dialog input is excluded.

## Commands

### Connect

```text
/connect grid.example.net admin
/connect grid.example.net admin --wapi-version 2.13 --ca-bundle "/path/to/trusted-ca.pem"
```

Enter the password in the masked dialog and press **Enter** (or select
**Connect**). Password submission is handled inside the dialog, never as a
command or activity-panel entry. Use **Escape** or **Cancel** to discard it.
Enter the password only in that masked field, not in the command itself. Credentials
are held in memory for the session and are not saved to disk by the application.
Do not include passwords in screenshots, issue reports, or terminal transcripts.

For an **explicitly approved non-production lab only**:

```text
/connect lab-grid.example.net admin --insecure
```

`--insecure` disables certificate and hostname verification for that connection.
The UI displays a warning. It must not be combined with `--ca-bundle`.
For production, omit `--insecure` and provide a trusted bundle when needed.
Never assume that encryption without certificate verification authenticates
the appliance.

### Browse and upload

```text
/list
/list /boot
/upload "./test.zip" /unique-test-name.zip
```

`/list` refreshes the current directory. Remote paths must be absolute POSIX
paths; traversal and URL escape syntax are rejected. The source must be a regular
local file. Uploading a ZIP transfers it as-is and **does not extract it**.
The destination directory must already exist.

Upload uses the documented sequence:

1. `POST fileop?_function=uploadinit`.
2. Multipart upload to the returned same-origin HTTPS URL.
3. `POST fileop?_function=setfiledest` with `dest_path`, `type=TFTP_FILE`,
   the transfer token, and `extract=false`.

Existing remote destinations are rejected by a preflight listing. WAPI does not
provide a documented atomic no-clobber guarantee for this workflow: another
client could create the same destination between the check and finalization.
Use unique filenames, especially for testing.

### Download WAPI-generated artifacts

```text
/download --artifact backup --output "./grid-backup.tar.gz"
/download --artifact logs --member member.example.net --output "./syslog.tar.gz"
/download --artifact logs --member member.example.net --log-type AUDITLOG --output "./audit.tar.gz"
/download --artifact support --member member.example.net --output "./support.tar.gz"
```

- **backup:** requests `getgriddata` with `type=BACKUP`.
- **logs:** requests `get_log_files`; requires a member. Supported log types:
  `SYSLOG`, `AUDITLOG`, `MSMGMTLOG`, `DELTALOG`, `OUTBOUND`, `PTOPLOG`,
  and `DISCOVERY_CSV_ERRLOG`. The default is `SYSLOG`; rotated logs are excluded.
- **support:** requests `get_support_bundle`; requires a member. Optional cache,
  core-file, log-file, and log-rotation collection flags are disabled to minimize
  appliance impact. This is not a full diagnostic bundle.

These operations can consume appliance resources and produce sensitive data.
Use the least-privileged account permitted for the operation and protect the
downloaded files. They are not automatically run during the upload lab test.

The application streams the returned URL into a temporary sibling file, calls
`downloadcomplete`, then publishes the completed file without replacing an
existing destination. Parent directories must already exist. Partial local
files are removed on failure. If appliance-side completion fails, the operation
is reported as failed; temporary appliance data may remain subject to NIOS
cleanup. Authentication is not sent to a different host or port, or through
redirects.

### Download existing distribution files over HTTP

```text
/download /test.cap --output "/Users/mragusa/test.cap"
/download /boot/config.cfg "./config.cfg"
/download --output "./selected-file.bin"
/download
```

For a connection to `10.113.21.71`, `/test.cap` is fetched from:

```text
http://10.113.21.71/test.cap
```

The positional destination form remains supported. Omit the remote path to use
the selected file-table entry; omit the destination to save under the remote
basename in the current working directory. Invalid or ambiguous options are
rejected. Existing local files and symlinks are never overwritten, and the parent
directory must exist.

HTTP retrieval uses a **separate client**, with no WAPI authentication, cookies,
or transfer tokens. Access is determined by the appliance's HTTP distribution
ACLs. The application does not change these ACLs or enable the service itself.
Redirects are refused; no alternate service or protocol is tried automatically.
`--insecure` affects WAPI TLS verification only; HTTP has no TLS to verify.

Downloads stream into a temporary sibling file and are published without replacing
an existing destination only after a successful transfer. Partial local files
are removed on failure. Sensitive capture/configuration files should be stored
in an appropriately protected directory.

`fileop read` exports WAPI object data, and `get_file_url` retrieves the URL
associated with a `fileop read` task; neither is used as a substitute for
distribution-file bytes.

### Session and help

```text
/help
/disconnect
/quit
```

## Failure handling and troubleshooting

| Symptom | Action |
| --- | --- |
| Certificate verification fails | Check the appliance hostname and certificate chain; supply a verified PEM CA bundle. Use `--insecure` only in an explicitly approved lab. |
| Connection or transfer times out | Check routing, HTTPS access, appliance load, and WAPI permissions. The default request timeout is 30 seconds; long-running artifact generation may exceed it. |
| HTTP error | Note the failing stage and any sanitized WAPI error code/message. Verify the selected WAPI version, account permissions, and requested object's availability. Raw responses, transfer URLs, and transfer tokens are not dumped. |
| Destination already exists | Choose another local or remote filename. The app does not delete or replace the existing file. |
| HTTP file download returns 403/404 or cannot connect | Check HTTP File Distribution, its client ACLs, LAN reachability on port 80, and the exact remote path. WAPI login success alone does not establish HTTP-service access. Redirects are not followed. |
| Upload finalization fails | Refresh the directory before retrying. A timeout can leave the final state uncertain; uploads are not automatically retried. |
| No generated artifact appears | Check the destination directory, selected member, and appliance permissions. Very large exports can exceed resource or timeout limits. |

Disconnecting closes the local session. Remote appliance authentication cookies
remain governed by NIOS session expiration; this implementation does not issue
an explicit WAPI logout request.

### Diagnosing an upload HTTP 400

An HTTP 400 alone does not identify the cause. Upload errors distinguish:

- **preflight/listing:** checking whether the remote destination already exists;
- **uploadinit:** asking WAPI to initialize a transfer;
- **multipart transfer:** sending the file to the returned HTTPS URL;
- **setfiledest:** placing the transferred file in the distribution directory.

When the appliance returns a structured WAPI error, the message includes its
sanitized `code` and `text` fields. Non-JSON error pages are not dumped. Preserve
the stage, status, and sanitized message when reporting a failure; do not enable
raw HTTP tracing or share credentials, tokens, response bodies, or packet-capture
contents. Request-format changes should be based on that evidence rather than
guessing from the HTTP status.

## Verification

Offline tests require no appliance or extra test dependency:

```sh
.venv/bin/python -m unittest discover -s tests -v
```

After `uv sync`, run the application's static checks:

```sh
uvx ty check main.py
uvx ruff check main.py
```

Ty is configured to resolve dependencies from the project's `.venv`, rather
than an unrelated activated environment. These commands check `main.py` only.

The offline tests cover the WAPI request sequence with mocked HTTP responses, TLS options,
pagination, malformed responses, path and transfer-URL validation, safe download
publication, and headless TUI interactions. Mocked tests do not prove live
appliance compatibility.

### Credential-free live HTTP check

To verify the existing lab `/test.cap` against a local fixture without uploading
or deleting appliance files:

```sh
NIOS_HTTP_LIVE_TEST=1 NIOS_HOST=10.113.21.71 \
NIOS_REMOTE_FILE=/test.cap NIOS_TEST_FILE="$PWD/test-dns-capture.cap" \
.venv/bin/python -m unittest discover -s tests -p test_live.py -v
```

The named local fixture must exist. No WAPI login is performed by this test;
it downloads into a temporary directory and compares file size and SHA-256.

### Explicit lab upload/download round-trip test

`tests/test_live.py` is skipped unless `NIOS_LIVE_TEST=1`. When opted in, it:

1. Connects to the explicitly configured lab.
2. Uploads the project's `test.zip` (or explicit `NIOS_TEST_FILE`) under a UUID-based remote name.
3. Checks that the uploaded file appears in the listing.
4. Downloads the copy through unauthenticated HTTP and verifies its SHA-256.
5. Deletes **only** that uniquely named test copy and verifies its absence.
6. Checks that the local fixture's SHA-256 checksum is unchanged.

This test requires HTTP File Distribution and appropriate ACLs in addition to WAPI.
It performs real upload and delete operations and must not target production.
Cleanup is attempted after upload failure too; network failure may prevent
cleanup, in which case inspect the lab for the UUID-named test file.

For the approved lab, the following zsh commands prompt without putting the
password in shell history. Set `NIOS_INSECURE=1` only if its TLS bypass is
explicitly approved; otherwise set `NIOS_CA_BUNDLE` to a trusted bundle path.

```sh
export NIOS_HOST=10.113.21.71
export NIOS_USERNAME=admin
export NIOS_WAPI_VERSION=2.13
export NIOS_LIVE_TEST=1
export NIOS_INSECURE=1  # Approved non-production lab ONLY.
# Optional when the default test.zip fixture is unavailable:
# export NIOS_TEST_FILE="/absolute/path/to/approved-test-file"
read -s "NIOS_PASSWORD?Lab password: "; printf '\n'
export NIOS_PASSWORD
.venv/bin/python -m unittest discover -s tests -p test_live.py -v
unset NIOS_PASSWORD NIOS_LIVE_TEST NIOS_INSECURE
```

Keep `test.zip` and downloaded appliance data out of commits unless their
contents have been reviewed and inclusion has been explicitly authorized.

## Implementation

- `main.py`: Textual application and slash-command handling.
- `nios_file_manager.tcss`: terminal layout and styling.
- `nios_client.py`: WAPI operations and isolated unauthenticated HTTP file downloads.
- `tests/`: offline client/TUI tests and opt-in live lab test.

## References

- [NIOS WAPI 2.13.7 fileop reference](https://ipam.illinois.edu/wapidoc/objects/fileop.html)
- [NIOS WAPI 2.13.7 tftpfiledir reference](https://ipam.illinois.edu/wapidoc/objects/tftpfiledir.html)
- [ibx-sdk file-operation helpers](https://infoblox-ps.github.io/ibx-sdk/classes/nios/fileop/)
- [Textual documentation](https://textual.textualize.io/)
