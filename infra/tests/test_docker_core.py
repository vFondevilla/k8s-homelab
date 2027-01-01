"""Exercise docker-core bootstrap without a real vault, guest, or Docker daemon."""

import importlib.util
import io
import os
import secrets
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError


STACK = Path(__file__).resolve().parents[1] / "stacks/proxmox/docker-core"
SPEC = importlib.util.spec_from_file_location("docker_core", STACK / "bootstrap.py")
core = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(core)


class DockerCore(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        core.PORTAINER = root / "portainer"
        core.BOOTSTRAP_FILE = root / "password"
        core.CONNECT = root / "1password-connect"
        core.CONNECT.mkdir()
        previous = os.umask(0o077)
        self.addCleanup(os.umask, previous)

    def test_credentials_fail_closed_and_never_overwrite_an_installation(self):
        target = core.CONNECT / "1password-credentials.json"
        with patch.object(core.sys, "stdin") as stdin, patch.object(core.os, "chown") as chown:
            for invalid in (b"", b"{}", b"null", b'{"verifier": "partial"}'):
                stdin.buffer = io.BytesIO(invalid)
                with self.assertRaises(SystemExit):
                    core.install_credentials()
                self.assertFalse(target.exists())
            valid = b'{"verifier":"test","encCredentials":"test","uniqueKey":"test"}'
            stdin.buffer = io.BytesIO(valid)
            core.install_credentials()
            core.install_credentials()
            self.assertEqual(target.read_bytes(), valid)
            self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o400)
            chown.assert_called_once_with(target.with_suffix(".tmp"), 999, 999)

    @patch.object(core.subprocess, "check_output")
    def test_admin_retry_reuses_private_password(self, logs):
        token = secrets.token_hex(32)
        logs.return_value = f"setup_token={token}"
        api = Mock(side_effect=[TimeoutError, None])
        with self.assertRaises(TimeoutError):
            core.initialize_admin(api)
        core.initialize_admin(api)
        self.assertEqual(api.call_args_list[0], api.call_args_list[1])
        self.assertEqual(stat.S_IMODE(core.BOOTSTRAP_FILE.stat().st_mode), 0o600)
        self.assertTrue(core.BOOTSTRAP_FILE.read_text().strip())
        self.assertEqual(api.call_args.args[2], {"X-Setup-Token": token})

    def test_git_source_rejects_unsafe_or_paused_sources_without_changing_them(self):
        source = {"id": 4, "url": core.REPOSITORY + ".git"}
        valid = {"interval": "5m", "connection": {"tlsSkipVerify": False}, "access": {}}
        for change in ({"interval": ""}, {"connection": {"tlsSkipVerify": True}},
                       {"access": {"public": True}}):
            with self.subTest(change=change):
                api = Mock(side_effect=[[source], valid | change])
                with self.assertRaises(SystemExit):
                    core.git_source(api)
                self.assertTrue(all(len(c.args) == 1 for c in api.call_args_list))

    @patch.object(core.time, "sleep")
    def test_gitops_tracks_main_and_waits_for_deployment(self, sleep):
        detail = {"interval": "5m", "connection": {"tlsSkipVerify": False}, "access": {}}
        git = {"ReferenceName": "refs/heads/main", "ConfigFilePath": "docker-compose/1password-connect/compose.yaml",
               "ConfigHash": "deployed"}
        active = {"Id": 9, "Name": "1password-connect", "EndpointId": 7,
                  "Status": 1, "GitSourceId": 4, "GitConfig": git}
        api = Mock(side_effect=[[], {"id": 4}, detail, [], {"Id": 9}, {"Id": 9, "Status": 3}, active])
        core.connect_stack(api, 7, "192.0.2.1")
        sleep.assert_called_once()
        self.assertEqual(api.call_args_list[1].args, ("gitops/sources/git", {
            "name": "k8s-homelab", "url": "https://github.com/vFondevilla/k8s-homelab",
            "administratorsOnly": True, "interval": "5m",
        }))
        self.assertEqual(api.call_args_list[4].args, ("stacks/create/standalone/repository?endpointId=7", {
            "Name": "1password-connect", "SourceID": 4,
            "RepositoryReferenceName": "refs/heads/main",
            "ComposeFile": git["ConfigFilePath"],
            "Env": [{"name": "GUEST_IP", "value": "192.0.2.1"}],
        }))
        self.assertTrue((STACK.parents[3] / core.COMPOSE_FILE).is_file())
        source = {"id": 4, "url": core.REPOSITORY}
        for stack in (active, active | {"GitConfig": None}, active | {"Status": 4},
                      active | {"GitConfig": git | {"ReferenceName": "refs/heads/test"}}):
            api = Mock(side_effect=[[source], detail, [stack], stack])
            if stack == active:
                core.connect_stack(api, 7, "192.0.2.1")
            else:
                with self.assertRaises(SystemExit):
                    core.connect_stack(api, 7, "192.0.2.1")
            self.assertTrue(all(len(c.args) == 1 for c in api.call_args_list))

    @patch.object(core.ssl, "create_default_context")
    @patch.object(core, "urlopen")
    def test_wait_for_business_license_before_configuring_gitops(self, urlopen, tls):
        core.BOOTSTRAP_FILE.write_text(secrets.token_urlsafe(32))
        urlopen.side_effect = [
            io.BytesIO(), io.BytesIO(b'{"jwt":""}'), io.BytesIO(b'{"valid":false}'),
        ]
        with self.assertRaisesRegex(SystemExit, "Activate Portainer Business Edition"):
            core.bootstrap("192.0.2.1")
        self.assertEqual([call.args[0].selector for call in urlopen.call_args_list], [
            "/api/users/admin/check", "/api/auth", "/api/licenses/info",
        ])

    @patch.object(core.ssl, "create_default_context")
    @patch.object(core, "urlopen")
    def test_no_login_after_removing_the_bootstrap_password(self, urlopen, tls):
        urlopen.side_effect = [io.BytesIO()]
        core.bootstrap("192.0.2.1")
        self.assertFalse(core.BOOTSTRAP_FILE.exists())

    @patch.object(core.ssl, "create_default_context")
    @patch.object(core, "urlopen", side_effect=HTTPError("", 403, "", {}, None))
    def test_admin_check_error_does_not_initialize(self, urlopen, tls):
        with self.assertRaises(HTTPError):
            core.bootstrap("192.0.2.1")
        self.assertFalse(core.BOOTSTRAP_FILE.exists())
