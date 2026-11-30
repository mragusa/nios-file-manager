"""Focused UI and worker completion regression tests."""
from __future__ import annotations

import asyncio
import unittest
from concurrent.futures import Future
from unittest.mock import Mock, patch

from main import NiosFileManager
from nios_client import GridInfo, RemoteFile


class ImmediateExecutor:
    """Executor stub whose submitted Future is already complete."""

    def submit(self, operation):
        future = Future()
        try:
            future.set_result(operation())
        except Exception as error:
            future.set_exception(error)
        return future

    def shutdown(self, **kwargs):
        pass


class TuiTests(unittest.IsolatedAsyncioTestCase):
    async def wait_until(self, predicate) -> None:
        for _ in range(50):
            if predicate():
                return
            await asyncio.sleep(0.02)
        self.fail("UI worker completion did not arrive")

    async def test_layout_help_and_file_directory_types(self) -> None:
        app = NiosFileManager()
        async with app.run_test(size=(100, 30)) as pilot:
            self.assertIsNotNone(app.screen.query_one("#files"))
            self.assertIn("Not connected", str(app.screen.query_one("#gridinfo").render()))
            await pilot.click("#cmd")
            await pilot.press(*list("/help"), "enter")
            self.assertEqual(app.screen.query_one("#cmd").value, "")

            directory = RemoteFile("folder", "/", "DIRECTORY", 1_700_000_000, "directory-ref")
            file = RemoteFile("archive.tgz", "/", "FILE", None, "file-ref")
            fake_client = Mock()
            fake_client.list_files.return_value = [directory, file]
            app.client = fake_client
            app._refresh_files("/")
            await self.wait_until(lambda: len(app.screen.query_one("#files").rows) == 2)
            table = app.screen.query_one("#files")
            self.assertTrue(str(table.get_row_at(0)[0]).startswith("📁"))
            self.assertTrue(str(table.get_row_at(1)[0]).strip().startswith("archive.tgz"))
            self.assertRegex(str(table.get_row_at(0)[2]), r"2023-11-1[45] \d{2}:\d{2}")
            self.assertEqual(str(table.get_row_at(1)[2]), "—")
            # Selected files are resolved by row key and accepted for download.
            table.move_cursor(row=1)
            with unittest.mock.patch.object(app, "_dispatch") as dispatch:
                app.cmd_download([])
            dispatch.assert_called_once()

    async def test_immediate_completed_future_posts_ui_completion(self) -> None:
        app = NiosFileManager()
        async with app.run_test(size=(100, 30)) as pilot:
            app.executor.shutdown(wait=True)
            app.executor = ImmediateExecutor()
            completed = []
            app._dispatch("instant success", lambda: "done",
                          lambda value, error: completed.append((value, error)))
            await pilot.pause()
            self.assertEqual(completed, [("done", None)])

            app._dispatch("instant failure", lambda: (_ for _ in ()).throw(ValueError("bad")),
                          lambda value, error: completed.append((value, error)))
            await pilot.pause()
            self.assertEqual(completed[-1][0], None)
            self.assertIsInstance(completed[-1][1], ValueError)

    async def test_download_file_arguments_and_selection(self) -> None:
        app = NiosFileManager()
        async with app.run_test(size=(100, 30)):
            client = Mock()
            app.client = client
            selected = RemoteFile("test.cap", "/", "FILE", None, "capture-ref")
            app.files = [selected]
            table = app.screen.query_one("#files")
            table.add_row("test.cap", "", "", key=selected.full_path)
            cases = [
                (["/test.cap", "--output", "/Users/mragusa/test.cap"],
                 "/test.cap", "/Users/mragusa/test.cap"),
                (["/test.cap", "/Users/mragusa/test.cap"],
                 "/test.cap", "/Users/mragusa/test.cap"),
                (["--output", "/Users/mragusa/test.cap"],
                 "/test.cap", "/Users/mragusa/test.cap"),
                ([], "/test.cap", "test.cap"),
                (["/test.cap"], "/test.cap", "test.cap"),
            ]
            for args, remote, local in cases:
                with self.subTest(args=args), patch.object(app, "_dispatch") as dispatch:
                    app.cmd_download(args)
                    dispatch.assert_called_once()
                    self.assertEqual(
                        dispatch.call_args.args[0],
                        f"Downloading {remote} via unauthenticated HTTP (unencrypted)",
                    )
                    dispatch.call_args.args[1]()
                    client.download.assert_called_once_with(remote, local, protocol="http")
                    client.reset_mock()

            for protocol, label in [
                ("http", "unauthenticated HTTP"),
                ("ftp", "anonymous FTP"),
                ("tftp", "unauthenticated TFTP"),
            ]:
                for args, remote, local in cases:
                    for position in range(len(args) + 1):
                        options = args[:position] + ["--protocol", protocol] + args[position:]
                        # Do not split an option from its required value.
                        if position and args[position - 1] == "--output":
                            continue
                        with self.subTest(args=options), patch.object(app, "_dispatch") as dispatch:
                            app.cmd_download(options)
                            dispatch.assert_called_once()
                            self.assertEqual(
                                dispatch.call_args.args[0],
                                f"Downloading {remote} via {label} (unencrypted)",
                            )
                            dispatch.call_args.args[1]()
                            client.download.assert_called_once_with(
                                remote, local, protocol=protocol
                            )
                            client.reset_mock()
            # A selected protocol applies only to that command.
            with patch.object(app, "_dispatch") as dispatch:
                app.cmd_download([])
                dispatch.call_args.args[1]()
                client.download.assert_called_once_with("/test.cap", "test.cap", protocol="http")

    async def test_download_rejects_invalid_arguments(self) -> None:
        app = NiosFileManager()
        async with app.run_test(size=(100, 30)):
            app.client = Mock()
            for args in [
                ["--output"], ["/test.cap", "--output"],
                ["--output", "--unknown"], ["/test.cap", "--unknown"],
                ["/test.cap", "local.cap", "extra.cap"],
                ["/test.cap", "local.cap", "--output", "other.cap"],
                ["--output", "one.cap", "--output", "two.cap"],
                ["--output", ""],
                ["--protocol"],
                ["--protocol", ""],
                ["--protocol", "--output", "local.cap"],
                ["--protocol", "https"],
                ["--protocol", "FTP"],
                ["--protocol", "http", "--protocol", "ftp"],
                ["--protocol", "tftp", "--protocol", "tftp"],
                ["--protocol", "ftp", "--output", "one", "--output", "two"],
                ["--artifact", "backup", "--output", "backup.tgz", "--protocol", "ftp"],
                ["--protocol", "ftp", "--artifact", "backup", "--output", "backup.tgz"],
            ]:
                with self.subTest(args=args), patch.object(app, "_dispatch") as dispatch:
                    with patch.object(app, "log_line") as log:
                        app.cmd_download(args)
                    dispatch.assert_not_called()
                    log.assert_called_once()
            app.client.download.assert_not_called()

    async def test_background_worker_success_and_failure(self) -> None:
        app = NiosFileManager()
        async with app.run_test(size=(100, 30)):
            results = []
            app._dispatch("background success", lambda: "ok",
                          lambda value, error: results.append((value, error)))
            app._dispatch("background failure", lambda: 1 / 0,
                          lambda value, error: results.append((value, error)))
            await self.wait_until(lambda: len(results) == 2)
            self.assertEqual(results[0], ("ok", None))
            self.assertIsInstance(results[1][1], ZeroDivisionError)

    async def test_small_status_panel_and_masked_connect_disconnect(self) -> None:
        app = NiosFileManager()
        fake_client = Mock()
        fake_client.connect.return_value = GridInfo(
            "Lab Grid", "nios-lab.example", "2.13", "Running"
        )
        fake_client.list_files.return_value = []
        with patch("main.NiosClient", return_value=fake_client) as client_factory:
            async with app.run_test(size=(80, 24)) as pilot:
                app.cmd_connect(["nios-lab.example", "operator", "--insecure"])
                await pilot.pause()
                dialog = app.screen
                password_input = dialog.query_one("#password")
                self.assertTrue(password_input.password)
                password_input.value = "lab-secret"
                await pilot.click("#cancel")
                await pilot.pause()
                self.assertNotIn("lab-secret", repr(app.screen.query_one("#activity").lines))

                app.cmd_connect(["nios-lab.example", "operator", "--insecure"])
                await pilot.pause()
                dialog = app.screen
                password_input = dialog.query_one("#password")
                password_input.value = "lab-secret"
                password_input.focus()
                with patch.object(app, "cmd_help") as command_handler:
                    await pilot.press("enter")
                    command_handler.assert_not_called()
                await self.wait_until(
                    lambda: "INSECURE TLS" in app.screen.query_one("#gridinfo").render().plain
                )
                fake_client.connect.assert_called_with("operator", "lab-secret")
                self.assertEqual(app.screen.query_one("#cmd").value, "")
                self.assertNotIn("lab-secret", app.screen.query_one("#cmd").history)
                panel = app.screen.query_one("#gridinfo")
                rendered = panel.render().plain.splitlines()
                content_lines = [line for line in rendered if line.strip()]
                self.assertLessEqual(len(content_lines), panel.content_size.height)
                self.assertIn("Lab Grid", panel.render().plain)
                self.assertIn("nios-lab.example", panel.render().plain)
                self.assertIn("WAPI 2.13", panel.render().plain)
                self.assertIn("Services Running", panel.render().plain)
                self.assertIn("INSECURE TLS", panel.render().plain)
                client_factory.assert_called_with(
                    "nios-lab.example", wapi_version="2.13",
                    ca_bundle=None, insecure=True
                )

                app.cmd_disconnect([])
                await self.wait_until(lambda: fake_client.disconnect.called)
                activity = repr(app.screen.query_one("#activity").lines)
                self.assertNotIn("lab-secret", activity)

    async def test_failed_connection_redacts_password_after_callback_returns(self) -> None:
        app = NiosFileManager()
        fake_client = Mock()
        secret = "synthetic-connect-secret"
        fake_client.connect.side_effect = ValueError(f"Rejected {secret}")
        with patch("main.NiosClient", return_value=fake_client):
            async with app.run_test(size=(100, 30)):
                with patch.object(app, "_finish") as finish:
                    app._connect_result(
                        ("nios-lab.example", "operator", secret), "2.13", None
                    )
                    await self.wait_until(lambda: finish.called)
                    error = finish.call_args.args[1]
                    self.assertIn("[redacted]", str(error))
                    self.assertNotIn(secret, str(error))
                    self.assertIsNone(app.client)
                    fake_client.disconnect.assert_called_once()

    async def test_command_history_navigation_and_deduplication(self) -> None:
        app = NiosFileManager()
        async with app.run_test(size=(100, 30)) as pilot:
            command = app.screen.query_one("#cmd")
            await pilot.press(*list("/help"), "enter")
            await pilot.press(*list("/disconnect"), "enter")
            await pilot.press(*list("/draft"))
            await pilot.press("up")
            self.assertEqual(command.value, "/disconnect")
            await pilot.press("up")
            self.assertEqual(command.value, "/help")
            await pilot.press("up")
            self.assertEqual(command.value, "/help")
            await pilot.press("down")
            self.assertEqual(command.value, "/disconnect")
            await pilot.press("down")
            self.assertEqual(command.value, "/draft")
            self.assertEqual(command.history, ["/help", "/disconnect"])


if __name__ == "__main__":
    unittest.main()
