#!/usr/bin/env python3
"""Textual interface for browsing NIOS files."""

from __future__ import annotations

import shlex
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, ClassVar

from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    RichLog,
    Static,
)

from nios_client import GridInfo, NiosClient, RemoteFile


class CommandInput(Input):
    """Command field with bounded, in-memory command history."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("up", "history_older", "Previous command", show=False, priority=True),
        Binding("down", "history_newer", "Next command", show=False, priority=True),
    ]

    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.history: list[str] = []
        self.history_index: int | None = None
        self.history_draft = ""

    def remember(self, command: str) -> None:
        if not self.history or self.history[-1] != command:
            self.history.append(command)
            del self.history[:-100]
        self.history_index = None

    def action_history_older(self) -> None:
        if not self.history:
            return
        if self.history_index is None:
            self.history_draft = self.value
            self.history_index = len(self.history) - 1
        else:
            self.history_index = max(0, self.history_index - 1)
        self.value = self.history[self.history_index]
        self.cursor_position = len(self.value)

    def action_history_newer(self) -> None:
        if self.history_index is None:
            return
        if self.history_index < len(self.history) - 1:
            self.history_index += 1
            self.value = self.history[self.history_index]
        else:
            self.history_index = None
            self.value = self.history_draft
        self.cursor_position = len(self.value)


class ConnectDialog(ModalScreen[tuple[str, str, str] | None]):
    CSS = """
    ConnectDialog { align: center middle; }
    #dialog { width: 64; height: auto; padding: 1 2; border: round $accent; background: $panel; }
    #dialog Input { margin: 1 0; }
    #dialog .buttons { height: 3; align-horizontal: right; }
    """

    def __init__(self, host: str, username: str):
        super().__init__()
        self.host, self.username = host, username

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Label("Connect to Grid · password is masked")
            yield Input(self.host, placeholder="Grid Manager host", id="host")
            yield Input(self.username, placeholder="Username", id="username")
            yield Input(placeholder="Password", password=True, id="password")
            with Horizontal(classes="buttons"):
                yield Button("Cancel", id="cancel")
                yield Button("Connect", variant="primary", id="connect")

    def on_mount(self) -> None:
        self.call_after_refresh(lambda: self.query_one("#password", Input).focus())

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "cancel":
            self._cancel()
        elif event.button.id == "connect":
            self._submit()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        fields = {"host": "#username", "username": "#password"}
        if event.input.id in fields:
            self.query_one(fields[event.input.id], Input).focus()
        elif event.input.id == "password":
            self._submit()

    def _submit(self) -> None:
        host_input = self.query_one("#host", Input)
        username_input = self.query_one("#username", Input)
        password_input = self.query_one("#password", Input)
        host = host_input.value.strip()
        username = username_input.value.strip()
        password = password_input.value
        password_input.value = ""
        if host and username and password:
            self.dismiss((host, username, password))
        else:
            self.notify("Host, username, and password are required.", severity="error")

    def _cancel(self) -> None:
        self.query_one("#password", Input).value = ""
        self.dismiss(None)

    def on_key(self, event) -> None:
        if event.key == "escape":
            self._cancel()


class OperationCompleted(Message):
    """Completion delivered through Textual's thread-safe message queue."""

    def __init__(
        self, callback: Any, value: Any, error: Exception | None, generation: int | None
    ):
        super().__init__()
        self.callback, self.value, self.error = callback, value, error
        self.generation = generation


class NiosFileManager(App):
    TITLE = "NIOS / FILE MANAGER"
    SUB_TITLE = "secure WAPI workspace"
    BINDINGS: ClassVar[list[BindingType]] = [
        ("d", "toggle_dark", "Theme"), ("ctrl+l", "focus_command", "Command")
    ]
    CSS_PATH = "nios_file_manager.tcss"

    def __init__(self) -> None:
        super().__init__()
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nios")
        self.client: NiosClient | None = None
        self.generation = 0
        self.files: list[RemoteFile] = []
        self.directory = "/"
        self.grid: GridInfo | None = None

    def compose(self) -> ComposeResult:
        yield Header()
        with Horizontal(id="workspace"):
            with Vertical(id="file-pane"):
                yield Static("REMOTE FILES  ·  /", id="path-label")
                yield DataTable(id="files", cursor_type="row")
                yield Static(
                    "↑ ↓ select   Enter open directory   /download uses selection",
                    id="file-hint",
                )
            with Vertical(id="side-pane"):
                yield Static(
                    "GRID STATUS\n\nNot connected\n\nUse /connect to begin.",
                    id="gridinfo",
                )
                yield Static("ACTIVITY", id="activity-title")
                yield RichLog(id="activity", wrap=True, markup=False)
                yield CommandInput(placeholder="/help  ·  Enter a command", id="cmd")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#files", DataTable)
        table.add_columns("Name", "Type", "Modified")
        self.query_one("#cmd", Input).focus()
        self.log_line("Ready. Type /help for commands.")

    def action_focus_command(self) -> None:
        self.query_one("#cmd", Input).focus()

    def log_line(self, message: str) -> None:
        self.query_one("#activity", RichLog).write(message)

    def _dispatch(
        self, label: str, operation: Any, done: Any, generation: int | None = None
    ) -> None:
        self.log_line(f"↻ {label}")
        future = self.executor.submit(operation)

        def finished(result: Future[Any]) -> None:
            error = CancelledError() if result.cancelled() else result.exception()
            if error is not None and not isinstance(error, Exception):
                raise error
            value = result.result() if error is None else None
            # A completed connection must not leak when the UI has shut down.
            if not self.post_message(
                OperationCompleted(done, value, error, generation)
            ) and (
                isinstance(value, tuple)
                and value
                and isinstance(value[0], NiosClient)
            ):
                value[0].disconnect()

        future.add_done_callback(finished)

    def on_operation_completed(self, message: OperationCompleted) -> None:
        if message.generation is not None and message.generation != self.generation:
            if (
                isinstance(message.value, tuple)
                and message.value
                and isinstance(message.value[0], NiosClient)
            ):
                message.value[0].disconnect()
            return
        message.callback(message.value, message.error)

    def _finish(self, value: Any, error: Exception | None) -> None:
        self.log_line(f"✓ {value}" if error is None else f"Error: {error}")

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id != "cmd":
            event.stop()
            return
        raw = event.value.strip()
        event.input.value = ""
        if not raw:
            return
        try:
            tokens = shlex.split(raw)
        except ValueError as exc:
            self.log_line(f"Parse error: {exc}")
            return
        cmd, *args = tokens
        cmd = cmd.removeprefix("/").lower()
        handlers = {
            "help": self.cmd_help,
            "connect": self.cmd_connect,
            "list": self.cmd_list,
            "upload": self.cmd_upload,
            "download": self.cmd_download,
            "disconnect": self.cmd_disconnect,
            "quit": self.cmd_quit,
        }
        handler = handlers.get(cmd)
        if handler is None:
            self.log_line(f"Unknown command: /{cmd} · try /help")
        else:
            command_input = self.query_one("#cmd", CommandInput)
            command_input.remember(raw)
            handler(args)

    def cmd_help(self, args: list[str]) -> None:
        self.log_line(
            " /connect <host> <username> [--wapi-version 2.13] [--ca-bundle PATH]\n"
            "          [--insecure] (disables certificate checks; lab use only)\n"
            " /list [directory] (use /list / to return to root)\n"
            " /upload LOCAL [REMOTE]\n"
            " /download [REMOTE [LOCAL]] [--output PATH] [--protocol http|ftp|tftp]\n"
            "   Existing files: HTTP (default, unauthenticated, unencrypted),\n"
            "   FTP (anonymous, unencrypted), TFTP (unauthenticated, unencrypted).\n"
            " /download --artifact backup|logs|support --output PATH (generated: WAPI)\n"
            " /disconnect   /help   /quit"
        )

    def cmd_connect(self, args: list[str]) -> None:
        if len(args) < 2:
            self.log_line(
                "Usage: /connect <host> <username> [--wapi-version 2.13] [--ca-bundle PATH]"
            )
            return
        host, username = args[:2]
        version, ca, insecure = "2.13", None, False
        try:
            rest = iter(args[2:])
            for flag in rest:
                if flag == "--wapi-version":
                    version = next(rest)
                elif flag == "--ca-bundle":
                    ca = next(rest)
                elif flag == "--insecure":
                    insecure = True
                else:
                    raise ValueError(f"Unknown option: {flag}")
        except (StopIteration, ValueError) as exc:
            self.log_line(f"Invalid connect options: {exc}")
            return
        if insecure and ca:
            self.log_line("Choose either --insecure or --ca-bundle, not both.")
            return
        if insecure:
            self.log_line(
                "WARNING: TLS certificate verification disabled for this connection."
            )
        self.push_screen(
            ConnectDialog(host, username),
            lambda result: self._connect_result(result, version, ca, insecure),
        )

    def _connect_result(
        self,
        credentials: tuple[str, str, str] | None,
        version: str,
        ca: str | None,
        insecure: bool = False,
    ) -> None:
        if not credentials:
            self.log_line("Connection cancelled.")
            return
        host, username, password = credentials
        self.generation += 1
        generation = self.generation
        previous = self.client
        if previous is not None:
            self.executor.submit(previous.disconnect)
        self.client = None
        self.grid = None
        self._clear_files()
        self._update_grid(None)

        def work(secret: str = password) -> tuple[NiosClient, GridInfo]:
            client = NiosClient(
                host, wapi_version=version, ca_bundle=ca, insecure=insecure
            )
            try:
                info = client.connect(username, secret)
                if generation != self.generation:
                    client.disconnect()
                return client, info
            except Exception:
                client.disconnect()
                raise

        def done(
            value: Any, error: Exception | None, secret: str = password
        ) -> None:
            if error:
                self._finish(None, RuntimeError(str(error).replace(secret, "[redacted]")))
                return
            self.client, self.grid = value
            self._update_grid(value[1], insecure)
            if insecure:
                self.log_line(
                    "INSECURE TLS SESSION — certificate verification is disabled."
                )
            self.log_line(f"Connected to {value[1].name} ({host}).")
            self._refresh_files("/")

        self._dispatch(
            "Connecting…" + (" [TLS verification disabled]" if insecure else ""),
            work,
            done,
            generation,
        )
        del password

    def _clear_files(self) -> None:
        self.files = []
        self.directory = "/"
        self.query_one("#files", DataTable).clear()
        self.query_one("#path-label", Static).update("REMOTE FILES  ·  /")

    def _update_grid(self, info: GridInfo | None, insecure: bool = False) -> None:
        panel = self.query_one("#gridinfo", Static)
        if info is None:
            panel.update("GRID STATUS\nNot connected")
            return
        width = max(12, panel.size.width - 4)
        lines = [
            self._fit(f"Grid {info.name}", width),
            self._fit(f"Host {info.host}", width),
            self._fit(f"WAPI {info.wapi_version}", width),
            self._fit(f"Services {info.service_status}", width),
            "⚠ INSECURE TLS" if insecure else "TLS verified",
        ]
        panel.update("\n".join(lines))

    @staticmethod
    def _fit(value: str, width: int) -> str:
        return value if len(value) <= width else value[: max(1, width - 1)] + "…"

    def cmd_list(self, args: list[str]) -> None:
        if not self.client:
            self.log_line("Connect first with /connect.")
            return
        self._refresh_files(args[0] if args else self.directory)

    def _refresh_files(self, directory: str) -> None:
        client, generation = self.client, self.generation
        if client is None:
            return

        def done(value: Any, error: Exception | None) -> None:
            if error:
                self._finish(None, error)
                return
            self.directory, self.files = directory, value
            table = self.query_one("#files", DataTable)
            table.clear()
            if directory != "/":
                table.add_row("↰  .. (parent)", "DIRECTORY", "", key="__parent__")
            for item in value:
                is_directory = item.type.upper() == "DIRECTORY"
                table.add_row(
                    ("📁 " if is_directory else "   ") + item.name,
                    item.type,
                    self._format_timestamp(item.last_modify),
                    key=item.full_path,
                )
            self.query_one("#path-label", Static).update(
                f"REMOTE FILES  ·  {directory}"
            )
            self.log_line(f"{len(value)} entries in {directory}.")

        self._dispatch(
            f"Listing {directory}",
            lambda: client.list_files(directory),
            done,
            generation,
        )

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        key = str(event.row_key.value)
        if key == "__parent__":
            self._refresh_files(str(Path(self.directory).parent))
            return
        item = next((file for file in self.files if file.full_path == key), None)
        if item and item.type.upper() == "DIRECTORY":
            self._refresh_files(item.full_path)

    @staticmethod
    def _format_timestamp(value: Any) -> str:
        if value is None:
            return "—"
        try:
            return datetime.fromtimestamp(float(value)).strftime("%Y-%m-%d %H:%M")
        except TypeError, ValueError, OSError, OverflowError:
            return str(value)

    def cmd_upload(self, args: list[str]) -> None:
        if not self.client:
            self.log_line("Connect first with /connect.")
            return
        if not args:
            self.log_line("Usage: /upload LOCAL_PATH [REMOTE_PATH]")
            return
        local = Path(args[0]).expanduser()
        remote = args[1] if len(args) > 1 else str(Path(self.directory) / local.name)
        if not remote.startswith("/"):
            self.log_line(
                "Remote upload path must be absolute (for example /directory/file)."
            )
            return
        client, generation = self.client, self.generation

        def preflight() -> bool:
            existing = client.list_files(str(Path(remote).parent))
            return any(f.full_path == remote for f in existing)

        def checked(exists: Any, error: Exception | None) -> None:
            if error:
                self._finish(None, error)
                return
            if exists:
                self.log_line(
                    f"Remote destination exists: {remote}. Choose a different name; existing files are never overwritten."
                )
                return
            self._dispatch(
                f"Uploading {local.name}",
                lambda: client.upload(str(local), remote),
                self._finish,
                generation,
            )

        self._dispatch(
            f"Checking remote destination {remote}", preflight, checked, generation
        )

    def cmd_download(self, args: list[str]) -> None:
        if not self.client:
            self.log_line("Connect first with /connect.")
            return
        if args and args[0] == "--artifact":
            if len(args) < 2:
                self.log_line(
                    "Usage: /download --artifact backup|logs|support --output PATH [--member HOST] [--log-type TYPE]"
                )
                return
            kind = args[1]
            options: dict[str, str] = {}
            try:
                index = 2
                while index < len(args):
                    flag = args[index]
                    if flag not in {
                        "--output",
                        "--member",
                        "--log-type",
                    } or index + 1 >= len(args):
                        raise ValueError(f"Invalid artifact option: {flag}")
                    options[flag] = args[index + 1]
                    index += 2
            except ValueError as exc:
                self.log_line(str(exc))
                return
            output = options.get("--output")
            if not output:
                self.log_line("Specify --output PATH.")
                return
            member = options.get("--member")
            log_type = options.get("--log-type", "SYSLOG")
            self._download_to(
                kind,
                output,
                lambda client, path: client.download_artifact(
                    kind, path, member, log_type
                ),
            )
            return
        positional: list[str] = []
        output: str | None = None
        protocol: str | None = None
        index = 0
        while index < len(args):
            argument = args[index]
            if argument == "--output":
                if (
                    output is not None
                    or index + 1 >= len(args)
                    or not args[index + 1]
                    or args[index + 1].startswith("-")
                ):
                    self.log_line("Specify --output PATH exactly once.")
                    return
                output = args[index + 1]
                index += 2
            elif argument == "--protocol":
                if (
                    protocol is not None
                    or index + 1 >= len(args)
                    or args[index + 1] not in {"http", "ftp", "tftp"}
                ):
                    self.log_line("Specify --protocol http|ftp|tftp exactly once.")
                    return
                protocol = args[index + 1]
                index += 2
            elif argument.startswith("-"):
                self.log_line(f"Unknown download option: {argument}")
                return
            else:
                positional.append(argument)
                index += 1
        if len(positional) > 2 or (output is not None and len(positional) > 1):
            self.log_line(
                "Usage: /download [REMOTE [LOCAL]] [--protocol http|ftp|tftp] or /download [REMOTE] --output PATH [--protocol http|ftp|tftp]."
            )
            return
        if positional:
            remote = positional[0]
        else:
            table = self.query_one("#files", DataTable)
            keys = list(table.rows)
            row = table.cursor_row
            key = str(keys[row].value) if row < len(keys) else ""
            selected = next(
                (file for file in self.files if file.full_path == key), None
            )
            if not selected or selected.type.upper() == "DIRECTORY":
                self.log_line(
                    "Select a file or use /download REMOTE_PATH [LOCAL_PATH]."
                )
                return
            remote = selected.full_path
        local = Path(
            output if output is not None else (
                positional[1] if len(positional) > 1 else Path(remote).name
            )
        ).expanduser()
        client = self.client
        if local.exists():
            self.log_line(
                f"Local destination exists: {local}. Choose a different name; existing files are never overwritten."
            )
            return
        protocol = protocol or "http"
        label = {
            "http": "unauthenticated HTTP",
            "ftp": "anonymous FTP",
            "tftp": "unauthenticated TFTP",
        }[protocol]
        self._dispatch(
            f"Downloading {remote} via {label} (unencrypted)",
            lambda: client.download(remote, str(local), protocol=protocol),
            self._finish,
            self.generation,
        )

    def _download_to(self, kind: str, output: str, operation: Any) -> None:
        if kind not in {"backup", "logs", "support"}:
            self.log_line("Artifact must be backup, logs, or support.")
            return
        client, generation, path = (
            self.client,
            self.generation,
            Path(output).expanduser(),
        )
        if path.exists():
            self.log_line(
                f"Local destination exists: {path}. Choose a different name; existing files are never overwritten."
            )
            return
        self._dispatch(
            f"Downloading {kind} artifact",
            lambda: operation(client, str(path)),
            self._finish,
            generation,
        )

    def cmd_disconnect(self, args: list[str]) -> None:
        if not self.client:
            if self.generation and self.grid is None:
                self.generation += 1
                self._clear_files()
                self.log_line("Pending connection cancelled.")
            else:
                self.log_line("Not connected.")
            return
        client = self.client
        self.generation += 1
        generation = self.generation
        self.client = None
        self.grid = None
        self._clear_files()
        self._update_grid(None)

        def done(value: Any, error: Exception | None) -> None:
            self._finish("Disconnected", error)

        self._dispatch("Disconnecting", client.disconnect, done, generation)

    def cmd_quit(self, args: list[str]) -> None:
        self.exit()

    def on_unmount(self) -> None:
        self.generation += 1
        if self.client is not None:
            self.executor.submit(self.client.disconnect)
            self.client = None
        self.executor.shutdown(wait=False, cancel_futures=False)

    def action_toggle_dark(self) -> None:
        self.theme = (
            "textual-dark" if self.theme == "textual-light" else "textual-light"
        )


if __name__ == "__main__":
    NiosFileManager().run()
