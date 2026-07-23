from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock


SCRIPT_DIR = Path(__file__).resolve().parents[1]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from paperdl.browser_session import (
    LIVE_EDGE_SESSION_MODE,
    _cdp_version,
    assert_source_browser_closed,
    build_cdp_command,
    confirm_live_edge_session,
    launch_cdp_browser,
    live_edge_session_path,
    managed_edge_user_data,
    open_live_edge_session,
    source_user_data_fingerprint,
    validate_live_edge_session,
    validate_login_confirmation,
    validate_loopback_cdp_endpoint,
    validate_profile_name,
)


def make_source_profile(root: Path, profile: str = "Default") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "Local State").write_text("{}", encoding="utf-8")
    profile_root = root / profile
    (profile_root / "Network").mkdir(parents=True)
    (profile_root / "Network" / "Cookies").write_bytes(b"sqlite")
    return profile_root


def write_confirmation(root: Path, payload) -> None:
    root.mkdir(parents=True, exist_ok=True)
    (root / "login_confirmation.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


def make_live_session(workspace_root: Path, profile: str = "Default"):
    user_data = workspace_root / "_private_runtime" / "browser_profile"
    make_source_profile(user_data, profile)
    return {
        "schema_version": 2,
        "mode": LIVE_EDGE_SESSION_MODE,
        "session_id": "a" * 32,
        "state": "awaiting_login",
        "user_data_relative": "_private_runtime/browser_profile",
        "user_data_fingerprint": source_user_data_fingerprint(user_data, profile),
        "profile_alias": profile,
        "cdp_endpoint": "http://127.0.0.1:9222",
        "browser_pid": 321,
        "process_creation_marker": 456,
        "browser_version": "Edg/150.0.0.0",
        "created_at": "2026-07-20T00:00:00Z",
        "secrets_recorded": False,
    }


class BrowserSessionTests(unittest.TestCase):
    def test_validate_profile_name_accepts_edge_directory_names(self):
        self.assertEqual(validate_profile_name("Default"), "Default")
        self.assertEqual(validate_profile_name("Profile 12"), "Profile 12")

    def test_validate_profile_name_rejects_paths_and_invalid_names(self):
        for value in ("", ".", "..", " Default", "Default ", "../Default", "A/B", "A\\B", "A:B", "A\nB"):
            with self.subTest(value=value), self.assertRaises((TypeError, ValueError)):
                validate_profile_name(value)
        with self.assertRaises(TypeError):
            validate_profile_name(None)

    def test_source_browser_requires_explicit_closed_confirmation(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "User Data"
            make_source_profile(root)
            with self.assertRaises(RuntimeError):
                assert_source_browser_closed(root, "Default", confirmed=False)
            with self.assertRaises(RuntimeError):
                assert_source_browser_closed(root, "Default", confirmed=1)

    def test_source_browser_validates_layout_and_returns_resolved_paths(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "User Data"
            profile_root = make_source_profile(root, "Profile 2")
            resolved_root, resolved_profile = assert_source_browser_closed(
                root, "Profile 2", confirmed=True
            )
            self.assertEqual(resolved_root, root.resolve())
            self.assertEqual(resolved_profile, profile_root.resolve())

    def test_source_browser_requires_local_state_profile_and_cookies(self):
        with tempfile.TemporaryDirectory() as raw:
            base = Path(raw)
            missing_root = base / "missing"
            with self.assertRaises(FileNotFoundError):
                assert_source_browser_closed(missing_root, "Default", confirmed=True)

            root = base / "User Data"
            root.mkdir()
            with self.assertRaises(FileNotFoundError):
                assert_source_browser_closed(root, "Default", confirmed=True)
            (root / "Local State").write_text("{}", encoding="utf-8")
            with self.assertRaises(FileNotFoundError):
                assert_source_browser_closed(root, "Default", confirmed=True)
            (root / "Default").mkdir()
            with self.assertRaises(FileNotFoundError):
                assert_source_browser_closed(root, "Default", confirmed=True)

    def test_source_browser_rejects_root_and_profile_locks(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw) / "User Data"
            profile_root = make_source_profile(root)
            for lock_path in (root / "SingletonLock", profile_root / "lockfile"):
                with self.subTest(lock=str(lock_path)):
                    lock_path.write_text("active", encoding="utf-8")
                    with self.assertRaises(RuntimeError):
                        assert_source_browser_closed(root, "Default", confirmed=True)
                    lock_path.unlink()

    def test_source_browser_rejects_remote_path_before_inspection(self):
        with mock.patch("paperdl.browser_session.is_unc_or_remote_path", return_value=True):
            with self.assertRaises(ValueError):
                assert_source_browser_closed(Path("C:/User Data"), "Default", confirmed=True)

    def test_login_confirmation_accepts_matching_profile_and_publishers(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            source_root = root / "Edge User Data"
            make_source_profile(source_root, "Profile 2")
            payload = {
                "schema_version": 1,
                "user_confirmation": "logged_in",
                "publishers": ["OUP", "rsc"],
                "source_profile_alias": "Profile 2",
                "source_user_data_fingerprint": source_user_data_fingerprint(source_root, "Profile 2"),
            }
            write_confirmation(root, payload)
            result = validate_login_confirmation(
                SimpleNamespace(root=root), ["oup", "RSC"], "profile 2", source_user_data=source_root
            )
            self.assertEqual(result, payload)

    def test_login_confirmation_requires_schema_confirmation_and_publisher_coverage(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            workspace = SimpleNamespace(root=root)
            with self.assertRaises(RuntimeError):
                validate_login_confirmation(workspace, ["oup"], "Default")
            invalid_payloads = (
                {"schema_version": 2, "user_confirmation": "logged_in", "publishers": ["oup"]},
                {"schema_version": 1, "user_confirmation": "pending", "publishers": ["oup"]},
                {"schema_version": 1, "user_confirmation": "logged_in", "publishers": "oup"},
                {"schema_version": 1, "user_confirmation": "logged_in", "publishers": []},
            )
            for payload in invalid_payloads:
                with self.subTest(payload=payload):
                    write_confirmation(root, payload)
                    with self.assertRaises(RuntimeError):
                        validate_login_confirmation(workspace, ["oup"], "Default")
            write_confirmation(
                root,
                {"schema_version": 1, "user_confirmation": "logged_in", "publishers": ["oup"]},
            )
            with self.assertRaises(RuntimeError):
                validate_login_confirmation(workspace, ["oup", "rsc"], "Default")

    def test_login_confirmation_rejects_profile_mismatch(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            write_confirmation(
                root,
                {
                    "schema_version": 1,
                    "user_confirmation": "logged_in",
                    "publishers": ["oup"],
                    "profile_alias": "Profile 1",
                },
            )
            with self.assertRaises(RuntimeError):
                validate_login_confirmation(root, ["oup"], "Profile 2")

    def test_login_confirmation_is_bound_to_edge_user_data_root(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            first = root / "Edge A"
            second = root / "Edge B"
            make_source_profile(first)
            make_source_profile(second)
            write_confirmation(
                root / "workspace",
                {
                    "schema_version": 1,
                    "user_confirmation": "logged_in",
                    "publishers": ["oup"],
                    "source_profile_alias": "Default",
                    "source_user_data_fingerprint": source_user_data_fingerprint(first, "Default"),
                },
            )
            validate_login_confirmation(
                root / "workspace", ["oup"], "Default", source_user_data=first
            )
            with self.assertRaises(RuntimeError):
                validate_login_confirmation(
                    root / "workspace", ["oup"], "Default", source_user_data=second
                )

    def test_legacy_login_confirmation_without_root_binding_is_rejected(self):
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            write_confirmation(
                root,
                {"schema_version": 1, "user_confirmation": "logged_in", "publishers": ["oup"]},
            )
            with self.assertRaises(RuntimeError):
                validate_login_confirmation(root, ["oup"], "Default")
            with self.assertRaises(RuntimeError):
                validate_login_confirmation(root, ["oup"], "Profile 1")

    def test_workspace_managed_live_edge_profile_stays_under_private_runtime(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = SimpleNamespace(root=Path(raw), config={})
            self.assertEqual(
                managed_edge_user_data(workspace),
                (Path(raw) / "_private_runtime" / "browser_profile").resolve(),
            )
            escaping = SimpleNamespace(
                root=Path(raw),
                config={"browser": {"profile_dir": "../outside"}},
            )
            with self.assertRaises(ValueError):
                managed_edge_user_data(escaping)

    def test_live_edge_endpoint_is_strictly_loopback_and_bare(self):
        self.assertEqual(
            validate_loopback_cdp_endpoint("http://127.0.0.1:9222"),
            "http://127.0.0.1:9222",
        )
        for value in (
            "https://127.0.0.1:9222",
            "http://localhost:9222",
            "http://127.0.0.1:9222/json/version",
            "http://user@127.0.0.1:9222",
            "http://example.org:9222",
        ):
            with self.subTest(endpoint=value), self.assertRaises(RuntimeError):
                validate_loopback_cdp_endpoint(value)

    def test_cdp_version_rejects_a_nonloopback_browser_websocket(self):
        class Response:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            def read(self, _size=-1):
                return json.dumps(self.payload).encode("utf-8")

        good = {
            "Browser": "Edg/150.0.0.0",
            "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/test",
        }
        with mock.patch(
            "paperdl.browser_session.urllib.request.urlopen",
            return_value=Response(good),
        ):
            self.assertEqual(_cdp_version("http://127.0.0.1:9222"), good)
        bad = {
            **good,
            "webSocketDebuggerUrl": "ws://example.org:9222/devtools/browser/test",
        }
        with mock.patch(
            "paperdl.browser_session.urllib.request.urlopen",
            return_value=Response(bad),
        ):
            with self.assertRaises(RuntimeError):
                _cdp_version("http://127.0.0.1:9222")

    def test_live_edge_session_validates_schema_process_profile_and_endpoint(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace_root = Path(raw)
            workspace = SimpleNamespace(root=workspace_root, config={})
            payload = make_live_session(workspace_root)
            session_path = live_edge_session_path(workspace)
            session_path.parent.mkdir(parents=True, exist_ok=True)
            session_path.write_text(json.dumps(payload), encoding="utf-8")
            version = {
                "Browser": "Edg/150.0.0.0",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/test",
            }
            with mock.patch("paperdl.browser_session._pid_is_running", return_value=True), mock.patch(
                "paperdl.browser_session.process_creation_marker", return_value=456
            ), mock.patch("paperdl.browser_session._cdp_version", return_value=version):
                result = validate_live_edge_session(workspace)
                self.assertEqual(result["session_id"], "a" * 32)
                self.assertEqual(result["user_data_root"], str(managed_edge_user_data(workspace)))

                payload["process_creation_marker"] = 999
                session_path.write_text(json.dumps(payload), encoding="utf-8")
                with self.assertRaises(RuntimeError):
                    validate_live_edge_session(workspace)

    def test_open_and_confirm_live_edge_session_keep_one_owned_process(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace = SimpleNamespace(root=Path(raw), config={})
            user_data = managed_edge_user_data(workspace)
            commands = []

            def fake_popen(command, **kwargs):
                commands.append((command, kwargs))
                (user_data / "Local State").write_text("{}", encoding="utf-8")
                return SimpleNamespace(pid=321)

            version = {
                "Browser": "Edg/150.0.0.0",
                "webSocketDebuggerUrl": "ws://127.0.0.1:9222/devtools/browser/test",
            }
            with mock.patch("paperdl.browser_session._free_loopback_port", return_value=9222), mock.patch(
                "paperdl.browser_session._wait_cdp_endpoint",
                return_value="http://127.0.0.1:9222",
            ), mock.patch(
                "paperdl.browser_session.process_creation_marker", return_value=456
            ), mock.patch(
                "paperdl.browser_session._cdp_version", return_value=version
            ), mock.patch(
                "paperdl.browser_session._open_cdp_tab",
                side_effect=({"id": "target-1"}, {"id": "target-2"}),
            ):
                opened = open_live_edge_session(
                    workspace,
                    "C:/Program Files/Microsoft/Edge/Application/msedge.exe",
                    ("https://doi.org/10.1038/a", "https://doi.org/10.1038/b"),
                    popen_factory=fake_popen,
                )
                self.assertEqual(opened["browser_pid"], 321)
                self.assertEqual(opened["opened_target_ids"], ["target-1", "target-2"])
                self.assertEqual(len(commands), 1)
                command_text = " ".join(commands[0][0]).casefold()
                self.assertNotIn("--enable-automation", command_text)
                self.assertNotIn("--test-type", command_text)
                self.assertNotIn("--disable-infobars", command_text)

            with mock.patch("paperdl.browser_session._pid_is_running", return_value=True), mock.patch(
                "paperdl.browser_session.process_creation_marker", return_value=456
            ), mock.patch("paperdl.browser_session._cdp_version", return_value=version):
                confirmed = confirm_live_edge_session(workspace)
            self.assertEqual(confirmed["state"], "login_confirmed")

    def test_schema_two_login_confirmation_binds_every_live_edge_field(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace_root = Path(raw)
            workspace = SimpleNamespace(root=workspace_root)
            live = make_live_session(workspace_root)
            live["state"] = "login_confirmed"
            confirmation = {
                "schema_version": 2,
                "user_confirmation": "logged_in",
                "publishers": ["oup"],
                "source_profile_alias": "Default",
                "source_user_data_fingerprint": live["user_data_fingerprint"],
                "edge_session_id": live["session_id"],
                "edge_browser_pid": live["browser_pid"],
                "edge_process_creation_marker": live["process_creation_marker"],
                "edge_cdp_endpoint": live["cdp_endpoint"],
            }
            write_confirmation(workspace_root, confirmation)
            self.assertEqual(
                validate_login_confirmation(
                    workspace,
                    ["oup"],
                    "Default",
                    live_session=live,
                ),
                confirmation,
            )
            for field, value in (
                ("edge_session_id", "b" * 32),
                ("edge_browser_pid", 999),
                ("edge_process_creation_marker", 999),
                ("edge_cdp_endpoint", "http://127.0.0.1:9333"),
                ("source_user_data_fingerprint", "f" * 64),
            ):
                with self.subTest(field=field):
                    changed = dict(confirmation)
                    changed[field] = value
                    write_confirmation(workspace_root, changed)
                    with self.assertRaises(RuntimeError):
                        validate_login_confirmation(
                            workspace,
                            ["oup"],
                            "Default",
                            live_session=live,
                        )

    def test_schema_two_confirmation_remains_valid_for_explicit_closed_profile_legacy_mode(self):
        with tempfile.TemporaryDirectory() as raw:
            workspace_root = Path(raw) / "workspace"
            source_root = Path(raw) / "closed-edge-profile"
            make_source_profile(source_root)
            confirmation = {
                "schema_version": 2,
                "user_confirmation": "logged_in",
                "publishers": ["oup"],
                "source_profile_alias": "Default",
                "source_user_data_fingerprint": source_user_data_fingerprint(
                    source_root,
                    "Default",
                ),
                "edge_session_id": "a" * 32,
                "edge_browser_pid": 321,
                "edge_process_creation_marker": 456,
                "edge_cdp_endpoint": "http://127.0.0.1:9222",
            }
            write_confirmation(workspace_root, confirmation)
            self.assertEqual(
                validate_login_confirmation(
                    SimpleNamespace(root=workspace_root),
                    ["oup"],
                    "Default",
                    source_user_data=source_root,
                ),
                confirmation,
            )

    def test_build_cdp_command_contains_only_allowlisted_non_automation_arguments(self):
        with tempfile.TemporaryDirectory() as raw:
            user_data = Path(raw) / "Private Profile"
            executable = Path(raw) / "chrome.exe"
            command = build_cdp_command(executable, user_data, 9222, profile="Default")
            self.assertEqual(command[0], str(executable))
            self.assertIn("--remote-debugging-address=127.0.0.1", command)
            self.assertIn("--remote-debugging-port=9222", command)
            self.assertIn("--user-data-dir=%s" % user_data.resolve(), command)
            self.assertIn("--profile-directory=Default", command)
            self.assertEqual(command[-1], "about:blank")
            joined = " ".join(command).casefold()
            self.assertNotIn("--enable-automation", joined)
            self.assertNotIn("--test-type", joined)
            self.assertNotIn("--disable-infobars", joined)

    def test_build_cdp_command_omits_profile_when_not_requested(self):
        with tempfile.TemporaryDirectory() as raw:
            command = build_cdp_command("msedge.exe", Path(raw), 1)
            self.assertFalse(any(value.startswith("--profile-directory=") for value in command))

    def test_build_cdp_command_rejects_invalid_ports_and_remote_data(self):
        with tempfile.TemporaryDirectory() as raw:
            for port in (0, 65536, -1, True, "9222"):
                with self.subTest(port=port), self.assertRaises(ValueError):
                    build_cdp_command("chrome.exe", Path(raw), port)
            build_cdp_command("chrome.exe", Path(raw), 65535)
            with mock.patch("paperdl.browser_session.is_unc_or_remote_path", return_value=True):
                with self.assertRaises(ValueError):
                    build_cdp_command("chrome.exe", Path(raw), 9222)

    def test_launch_cdp_browser_uses_injected_popen_without_shell(self):
        with tempfile.TemporaryDirectory() as raw:
            calls = []
            sentinel = object()

            def fake_popen(command, **kwargs):
                calls.append((command, kwargs))
                return sentinel

            result = launch_cdp_browser(
                "chrome.exe", Path(raw), 9333, profile="Default", popen_factory=fake_popen
            )
            self.assertIs(result, sentinel)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1], {"close_fds": True})
            self.assertNotIn("--enable-automation", calls[0][0])


if __name__ == "__main__":
    unittest.main()
