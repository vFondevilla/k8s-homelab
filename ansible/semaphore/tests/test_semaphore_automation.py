"""Offline tests for the shipped catalog, bootstrap and acceptance checks."""

import json
import os
import sys
from types import SimpleNamespace
import unittest
import unittest.mock
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]
sys.path.insert(0, str(HERE.parent))

import provision  # noqa: E402
import verify  # noqa: E402

CATALOG = provision.load_catalog()


# --- fakes ----------------------------------------------------------------------


class FakeApi:
    """In-memory stand-in for provision.Api recording every call."""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def _respond(self, method, path, body):
        self.calls.append((method, path, body))
        key = (method, path)
        if key not in self.responses:
            raise AssertionError(f"unexpected API call: {method} {path}")
        response = self.responses[key]
        if isinstance(response, Exception):
            raise response
        return response

    def request(self, method, path, body=None, ok=(200, 201, 204)):
        return 200, {}, self._respond(method, path, body)

    def get(self, path, **kwargs):
        return self._respond("GET", path, None)

    def post(self, path, body=None, **kwargs):
        return self._respond("POST", path, body)

    def put(self, path, body=None, **kwargs):
        return self._respond("PUT", path, body)

    def posts_to(self, path):
        return [call for call in self.calls if call[0] == "POST" and call[1] == path]

    def puts_to(self, path):
        return [call for call in self.calls if call[0] == "PUT" and call[1] == path]


class Opts:
    """Stand-in for verify.py's argparse namespace."""

    def __init__(self, **kwargs):
        self.expect_sha = None
        self.task_timeout = 5
        for key, value in kwargs.items():
            setattr(self, key, value)


# --- catalog contract -----------------------------------------------------------


class CatalogContractTests(unittest.TestCase):
    def test_required_sections(self):
        for section in ("semaphore", "onepassword", "identity", "project", "repository",
                        "inventory", "keys", "template", "schedule", "integration", "mcp"):
            self.assertIn(section, CATALOG)

    def test_project_concurrency_is_one(self):
        self.assertEqual(CATALOG["project"]["max_parallel_tasks"], 1)

    def test_repository_targets_public_homelab_main(self):
        spec = CATALOG["repository"]
        self.assertEqual(spec["git_url"], "https://github.com/vFondevilla/k8s-homelab.git")
        self.assertEqual(spec["git_branch"], "main")

    def test_inventory_is_the_repo_file_with_gx10_group(self):
        spec = CATALOG["inventory"]
        self.assertEqual(spec["type"], "file")
        inventory_path = ROOT / spec["path"]
        self.assertTrue(inventory_path.is_file(), f"{spec['path']} must exist in the repo")
        text = inventory_path.read_text()
        self.assertIn("gx10:", text, "the file inventory must define the gx10 group")
        host_vars = ROOT / "ansible/host_vars/gx10.yml"
        self.assertTrue(host_vars.is_file())
        self.assertIn("gx10_inference_service", host_vars.read_text(),
                      "gx10.yml playbook asserts gx10_inference_service")

    def test_template_is_check_mode_gx10_only(self):
        spec = CATALOG["template"]
        self.assertEqual(spec["name"], "gx10-check")
        self.assertEqual(spec["playbook"], "ansible/gx10.yml")
        self.assertTrue((ROOT / spec["playbook"]).is_file(),
                        "the template playbook must exist in the repo")
        self.assertEqual(spec["arguments"], ["--check"],
                         "template-owned --check travels in the template arguments")
        self.assertEqual(spec["task_params"]["limit"], ["gx10"], "GX10 only")
        self.assertTrue(spec["task_params"]["hide_dry_run"])
        self.assertTrue(spec["task_params"]["hide_diff"])
        for flag in ("allow_override_inventory", "allow_override_limit",
                     "allow_override_tags", "allow_override_skip_tags",
                     "allow_override_skip_galaxy_install", "allow_debug"):
            self.assertFalse(spec["task_params"][flag], f"{flag} must stay false")

    def test_schedule_is_five_field_cron(self):
        self.assertTrue(provision.cron_fields_ok(CATALOG["schedule"]["cron_format"]))

    def test_integration_is_fixed_hmac_with_key_store_secret(self):
        spec = CATALOG["integration"]
        self.assertEqual(spec["auth_method"], "hmac")
        self.assertTrue(spec["auth_header"])
        keys = {key["name"]: key for key in CATALOG["keys"]}
        secret_key = keys[spec["auth_secret_key"]]
        self.assertEqual(secret_key["type"], "string",
                         "integration secrets need a string or login_password key")
        self.assertIn(secret_key["secret_field"], CATALOG["onepassword"]["inputs"])

    def test_key_names_unique_and_ssh_key_wired(self):
        names = [key["name"] for key in CATALOG["keys"]]
        self.assertEqual(len(names), len(set(names)))
        keys = {key["name"]: key for key in CATALOG["keys"]}
        ssh = keys[CATALOG["inventory"]["ssh_key"]]
        self.assertEqual(ssh["type"], "ssh")
        self.assertEqual(ssh["login"], CATALOG["inventory"]["ssh_login"])
        self.assertIn(ssh["secret_field"], CATALOG["onepassword"]["inputs"])

    def test_mcp_adapter_pinned_with_verified_tools(self):
        spec = CATALOG["mcp"]
        self.assertEqual(spec["package"], "semaphore-mcp")
        self.assertEqual(spec["version"], "1.0.6")
        self.assertEqual(spec["transport"], "stdio")
        self.assertEqual(spec["tools"], {
            "launch": "run_task",
            "status": "get_task",
            "raw_output": "get_task_raw_output",
        })

    def test_identity_is_dedicated_task_runner(self):
        spec = CATALOG["identity"]
        self.assertEqual(spec["username"], "task-runner")
        self.assertEqual(spec["project_role"], "task_runner")

    def test_key_specs_refer_to_catalog_inputs(self):
        for spec in CATALOG["keys"]:
            if spec["type"] != "none":
                self.assertIn(spec["secret_field"], CATALOG["onepassword"]["inputs"])
            self.assertFalse({"private_key", "string", "passphrase", "password"} & spec.keys())

    def test_onepassword_references_are_labels_not_values(self):
        opcfg = CATALOG["onepassword"]
        for group in ("inputs", "outputs"):
            for key, label in opcfg[group].items():
                self.assertRegex(key, r"^[a-z0-9_]+$", f"{group}.{key} must be an identifier")
                self.assertIsInstance(label, str)
                self.assertRegex(label, r"^op://[^/]+/[^/]+/[^/]+$")


# --- provision.py units -----------------------------------------------------------


class ProvisionUnitTests(unittest.TestCase):
    def test_cron_fields_ok(self):
        self.assertTrue(provision.cron_fields_ok("30 5 * * *"))
        self.assertTrue(provision.cron_fields_ok("*/15 * * * *"))
        self.assertFalse(provision.cron_fields_ok("30 5 * *"))
        self.assertFalse(provision.cron_fields_ok("30 5 * * * *"))
        self.assertFalse(provision.cron_fields_ok("nonsense"))

    def test_token_url_in_errors_is_redacted(self):
        self.assertEqual(provision.safe_path("/user/tokens/private"), "/user/tokens/<id>")

    def test_absent_false_flag_and_json_spacing_are_not_drift(self):
        self.assertTrue(provision.equivalent("allow_override_args_in_task", None, False))
        self.assertTrue(provision.equivalent("arguments", '[ "--check" ]', '["--check"]'))

    def test_ensure_project_creates_with_concurrency(self):
        api = FakeApi({("GET", "/projects"): [],
                       ("POST", "/projects"): {"id": 7, "name": "homelab-ansible"}})
        provisioner = provision.Provisioner(CATALOG, api, {}, plan=False)
        project = provisioner.ensure_project()
        self.assertEqual(project["id"], 7)
        posts = api.posts_to("/projects")
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0][2]["max_parallel_tasks"], 1)
        self.assertEqual(posts[0][2]["name"], "homelab-ansible")

    def test_ensure_project_is_idempotent(self):
        existing = {"id": 7, "name": "homelab-ansible", "max_parallel_tasks": 1}
        api = FakeApi({("GET", "/projects"): [existing]})
        provisioner = provision.Provisioner(CATALOG, api, {}, plan=False)
        provisioner.ensure_project()
        provisioner.ensure_project()
        self.assertEqual(api.posts_to("/projects"), [])
        self.assertEqual(api.puts_to("/project/7"), [])

    def test_ensure_project_reconciles_concurrency_drift(self):
        existing = {"id": 7, "name": "homelab-ansible", "max_parallel_tasks": 0}
        api = FakeApi({("GET", "/projects"): [existing],
                       ("PUT", "/project/7"): {"id": 7, "max_parallel_tasks": 1}})
        provisioner = provision.Provisioner(CATALOG, api, {}, plan=False)
        provisioner.ensure_project()
        puts = api.puts_to("/project/7")
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][2]["max_parallel_tasks"], 1)

    def test_ensure_key_rejects_type_drift(self):
        api = FakeApi({("GET", "/project/7/keys"): [{"id": 3, "name": "gx10-ssh",
                                                      "type": "none"}]})
        provisioner = provision.Provisioner(CATALOG, api, {}, plan=False)
        spec = next(k for k in CATALOG["keys"] if k["name"] == "gx10-ssh")
        with self.assertRaises(provision.ProvisionError):
            provisioner.ensure_key(7, spec)

    def test_ensure_key_creates_ssh_credential_from_secret(self):
        spec = next(k for k in CATALOG["keys"] if k["name"] == "gx10-ssh")
        secrets = {spec["secret_field"]: "PRIVATE-KEY-MATERIAL"}
        api = FakeApi({("GET", "/project/7/keys"): [],
                       ("POST", "/project/7/keys"): {"id": 4, "name": "gx10-ssh",
                                                     "type": "ssh"}})
        provisioner = provision.Provisioner(CATALOG, api, secrets, plan=False)
        provisioner.ensure_key(7, spec)
        body = api.posts_to("/project/7/keys")[0][2]
        self.assertEqual(body["type"], "ssh")
        self.assertEqual(body["ssh"]["login"], "victor")
        self.assertEqual(body["ssh"]["private_key"], "PRIVATE-KEY-MATERIAL\n")
        self.assertNotIn("passphrase", body["ssh"], "empty passphrase must be omitted")

    def test_ensure_template_payload_is_check_mode_gx10(self):
        api = FakeApi({("GET", "/project/7/templates"): [],
                       ("POST", "/project/7/templates"): {"id": 11, "name": "gx10-check"}})
        provisioner = provision.Provisioner(CATALOG, api, {}, plan=False)
        provisioner.ensure_template(7, {"id": 5}, {"id": 6}, CATALOG["template"])
        body = api.posts_to("/project/7/templates")[0][2]
        self.assertEqual(body["name"], "gx10-check")
        self.assertEqual(body["playbook"], "ansible/gx10.yml")
        self.assertEqual(body["app"], "ansible")
        self.assertEqual(json.loads(body["arguments"]), ["--check"])
        self.assertEqual(body["task_params"]["limit"], ["gx10"])
        self.assertTrue(body["task_params"]["hide_dry_run"])
        self.assertFalse(body["allow_override_args_in_task"])

    def test_ensure_template_detects_arguments_drift(self):
        existing = {"id": 11, "name": "gx10-check", "playbook": "ansible/gx10.yml",
                    "app": "ansible", "arguments": "[]", "task_params": {"limit": ["gx10"]},
                    "repository_id": 5, "inventory_id": 6,
                    "allow_override_args_in_task": False}
        api = FakeApi({("GET", "/project/7/templates"): [existing],
                       ("PUT", "/project/7/templates/11"): existing})
        provisioner = provision.Provisioner(CATALOG, api, {}, plan=False)
        provisioner.ensure_template(7, {"id": 5}, {"id": 6}, CATALOG["template"])
        puts = api.puts_to("/project/7/templates/11")
        self.assertEqual(len(puts), 1)
        self.assertEqual(json.loads(puts[0][2]["arguments"]), ["--check"])

    def test_llm01_catalog_provisions_manual_tasks_in_a_separate_project(self):
        catalog_path = ROOT / "ansible/semaphore/catalog-llm01.yml"
        api = FakeApi({
            ("GET", "/runners"): [{"name": "management-global", "registered": True,
                                   "active": True, "is_default": True, "max_parallel_tasks": 1}],
            ("GET", "/projects"): [],
            ("POST", "/projects"): {"id": 7, "name": "homelab-llm01"},
            ("GET", "/project/7/keys"): [{"id": 1, "name": "github-public-anonymous", "type": "none"},
                                         {"id": 2, "name": "llm01-ssh", "type": "ssh"}],
            ("GET", "/project/7/repositories"): [],
            ("POST", "/project/7/repositories"): {"id": 3},
            ("GET", "/project/7/inventory"): [],
            ("POST", "/project/7/inventory"): {"id": 4},
            ("GET", "/project/7/templates"): [],
            ("POST", "/project/7/templates"): {"id": 5},
        })
        with unittest.mock.patch.dict(os.environ, {"SEMAPHORE_URL": "https://semaphore.example"}), \
                unittest.mock.patch.object(provision, "resolve_secrets", return_value={}), \
                unittest.mock.patch.object(provision, "build_admin_api", return_value=api):
            opts = Opts(catalog=str(catalog_path), plan=False, no_op_write=False)
            self.assertEqual(provision.run(opts), 0)

        self.assertEqual(api.posts_to("/projects")[0][2]["name"], "homelab-llm01")
        self.assertEqual(api.posts_to("/project/7/inventory")[0][2]["ssh_key_id"], 2)
        check, apply = [body for _, _, body in api.posts_to("/project/7/templates")]
        self.assertEqual((check["name"], apply["name"]), ("llm01-check", "llm01-apply"))
        self.assertEqual(json.loads(check["arguments"]), ["--check", "--diff"])
        self.assertEqual(json.loads(apply["arguments"]), [])
        for template in (check, apply):
            self.assertEqual(template["git_branch"], "main")
            self.assertEqual(template["playbook"], "ansible/llm01.yml")
            self.assertEqual(template["task_params"]["limit"], ["llm01"])
            self.assertFalse(template["task_params"]["allow_override_limit"])
            self.assertFalse(template["allow_override_args_in_task"])
            self.assertFalse(template["allow_override_branch_in_task"])

    def test_ensure_integration_payload_and_secret_type(self):
        keys = [{"id": 9, "name": "webhook-hmac", "type": "string"}]
        api = FakeApi({("GET", "/project/7/keys"): keys,
                       ("GET", "/project/7/integrations"): [],
                       ("POST", "/project/7/integrations"): {"id": 13}})
        provisioner = provision.Provisioner(CATALOG, api, {}, plan=False)
        provisioner.ensure_integration(7, {"id": 11})
        body = api.posts_to("/project/7/integrations")[0][2]
        self.assertEqual(body["auth_method"], "hmac")
        self.assertEqual(body["auth_header"], CATALOG["integration"]["auth_header"])
        self.assertEqual(body["auth_secret_id"], 9)
        self.assertFalse(body["searchable"])

        wrong = FakeApi({("GET", "/project/7/keys"): [{"id": 9, "name": "webhook-hmac",
                                                       "type": "ssh"}],
                         ("GET", "/project/7/integrations"): []})
        provisioner = provision.Provisioner(CATALOG, wrong, {}, plan=False)
        with self.assertRaises(provision.ProvisionError):
            provisioner.ensure_integration(7, {"id": 11})

    def test_resolve_secrets_plan_mode_reads_only_admin(self):
        refs = CATALOG["onepassword"]["inputs"]
        with unittest.mock.patch.dict(os.environ, {"SEMAPHORE_ADMIN_TOKEN": ""}), \
                unittest.mock.patch.object(provision, "read_ref", side_effect=["admin", "pw"]) as read:
            secrets = provision.resolve_secrets(CATALOG, plan=True)
        self.assertEqual(secrets, {"admin_username": "admin", "admin_password": "pw"})
        self.assertEqual(read.call_args_list, [unittest.mock.call(refs[name]) for name in secrets])

    def test_resolve_secrets_fails_on_unavailable_input(self):
        with unittest.mock.patch.object(provision, "read_ref", side_effect=provision.ProvisionError("missing")):
            with self.assertRaises(provision.ProvisionError):
                provision.resolve_secrets(CATALOG, plan=False)

    def test_literal_field_value_is_rejected_without_printing_or_passing_it_to_op(self):
        value = "example field label"
        with unittest.mock.patch.object(provision.subprocess, "run") as op:
            with self.assertRaises(provision.ProvisionError) as raised:
                provision.read_ref(value)
        op.assert_not_called()
        self.assertNotIn(value, str(raised.exception))

    def test_first_plan_skips_project_scoped_requests(self):
        api = FakeApi()
        planner = provision.Provisioner(CATALOG, api, {}, plan=True)
        for key in CATALOG["keys"]:
            planner.ensure_key(None, key)
        repo = planner.ensure_repository(None)
        inv = planner.ensure_inventory(None)
        tmpl = planner.ensure_template(None, repo, inv, CATALOG["template"])
        planner.ensure_integration(None, tmpl)
        planner.ensure_schedule(None, tmpl)
        self.assertFalse(api.calls)

    def test_runner_self_registration_is_made_default(self):
        runner = {"id": 8, "name": CATALOG["runner"]["name"], "registered": True,
                  "active": True, "is_default": False, "max_parallel_tasks": 1}
        api = FakeApi({("GET", "/runners"): [runner], ("PUT", "/runners/8"): None})
        provision.Provisioner(CATALOG, api, {}).ensure_runner()
        self.assertTrue(api.puts_to("/runners/8")[0][2]["is_default"])


class VerifyUnitTests(unittest.TestCase):
    def test_hmac_signature_matches_rfc4231_case1(self):
        # RFC 4231 test case 1: key = 0x0b * 20, data = "Hi There".
        signature = verify.hmac_signature("\x0b" * 20, b"Hi There")
        self.assertEqual(signature,
                         "b0344c61d8db38535ca8afceaf0bf12b881dc200c9833da726e9376c2e32cff7")

    def test_terminal_statuses_match_task_logger(self):
        # pkg/task_logger IsFinished(): stopped, success, error.
        self.assertEqual(set(verify.TERMINAL_STATUSES), {"success", "error", "stopped"})

    def test_check_commit(self):
        sha = "a" * 40
        verify.check_commit({"id": 1, "commit_hash": sha.upper()}, sha)
        with self.assertRaises(verify.VerifyError):
            verify.check_commit({"id": 1, "commit_hash": "b" * 40}, sha)
        with self.assertRaises(verify.VerifyError):
            verify.check_commit({"id": 1}, sha)

    def test_expected_sha_flag_skips_network(self):
        opts = Opts(expect_sha="A" * 40)
        self.assertEqual(verify.expected_commit_sha(opts), "a" * 40)

    def test_mcp_sdk_decodes_structured_task_and_plain_log(self):
        task = {"task": {"id": 42}}
        reply = SimpleNamespace(isError=False, structuredContent={"result": task})
        self.assertEqual(verify.mcp_result(reply), task)
        reply.structuredContent = None
        reply.content = [SimpleNamespace(text="PLAY RECAP")]
        self.assertEqual(verify.mcp_result(reply), "PLAY RECAP")

    def test_colored_recap_requires_successful_target(self):
        self.assertIsNone(verify.gx10_recap("no hosts matched"))
        recap = "\x1b[32mgx10   : ok=9 changed=0 unreachable=0 failed=0\x1b[0m"
        self.assertIn("ok=9", verify.gx10_recap(recap))
        with self.assertRaises(verify.VerifyError):
            verify.gx10_recap(recap.replace("failed=0", "failed=1"))


class VerifierShapeTests(unittest.TestCase):
    """check_shapes encodes the live invariants; exercise pass and drift."""

    def world(self, **overrides):
        template = {
            "id": 11, "name": "gx10-check", "playbook": "ansible/gx10.yml",
            "app": "ansible", "arguments": json.dumps(["--check"]),
            "task_params": {"limit": ["gx10"], "hide_dry_run": True, "hide_diff": True},
            "allow_override_args_in_task": False, "inventory_id": 6, "repository_id": 5,
            "git_branch": "main",
        }
        world = {
            ("GET", "/runners"): [{"id": 1, "name": "management-global", "active": True,
                                    "registered": True, "is_default": True}],
            ("GET", "/project/7/integrations/13/aliases"): [
                {"url": "https://semaphore.example/api/integrations/alias"}],
            ("GET", "/projects"): [{"id": 7, "name": "homelab-ansible",
                                    "max_parallel_tasks": 1}],
            ("GET", "/project/7/keys"): [
                {"id": 3, "name": "github-public-anonymous", "type": "none"},
                {"id": 4, "name": "gx10-ssh", "type": "ssh"},
                {"id": 9, "name": "webhook-hmac", "type": "string"},
            ],
            ("GET", "/project/7/repositories"): [
                {"id": 5, "name": "k8s-homelab",
                 "git_url": "https://github.com/vFondevilla/k8s-homelab.git",
                 "git_branch": "main", "ssh_key_id": 3}],
            ("GET", "/project/7/inventory"): [
                {"id": 6, "name": "homelab-inventory", "type": "file",
                 "inventory": "ansible/inventory.yml", "ssh_key_id": 4}],
            ("GET", "/project/7/templates"): [template],
            ("GET", "/project/7/schedules"): [
                {"id": 12, "name": "gx10-check-daily", "cron_format": CATALOG["schedule"]["cron_format"],
                 "template_id": 11, "active": True}],
            ("GET", "/project/7/integrations"): [
                {"id": 13, "name": "gx10-check-webhook", "auth_method": "hmac",
                 "auth_header": CATALOG["integration"]["auth_header"],
                 "template_id": 11, "auth_secret_id": 9, "searchable": False}],
            ("GET", "/project/7/users"): [
                {"id": 2, "username": "task-runner", "roles": ["task_runner"]}],
        }
        for key, value in overrides.items():
            world[key] = value
        return world

    def verifier(self, world, **opts):
        api = FakeApi(world)
        fields = {"webhook_url": "https://semaphore.example/api/integrations/alias"}
        return verify.Verifier(CATALOG, api, fields, Opts(**opts), "a" * 40)

    def test_shapes_pass(self):
        verifier = self.verifier(self.world())
        detail = verifier.check_shapes()
        self.assertIn("template 11", detail)

    def test_shapes_fail_on_concurrency_drift(self):
        world = self.world()
        world[("GET", "/projects")] = [{"id": 7, "name": "homelab-ansible",
                                        "max_parallel_tasks": 0}]
        with self.assertRaises(verify.VerifyError):
            self.verifier(world).check_shapes()

    def test_shapes_fail_on_missing_template_check(self):
        world = self.world()
        world[("GET", "/project/7/templates")] = [{
            "id": 11, "name": "gx10-check", "playbook": "ansible/gx10.yml",
            "app": "ansible", "arguments": json.dumps(["--check"]),
            "task_params": {"limit": ["gx10"]},
        }]
        with self.assertRaises(verify.VerifyError):
            self.verifier(world).check_shapes()

    def test_shapes_fail_on_inventory_without_ssh_key(self):
        world = self.world()
        world[("GET", "/project/7/inventory")] = [
            {"id": 6, "name": "homelab-inventory", "type": "file",
             "inventory": "ansible/inventory.yml", "ssh_key_id": None}]
        with self.assertRaises(verify.VerifyError):
            self.verifier(world).check_shapes()

    def test_shapes_fail_on_integration_without_secret(self):
        world = self.world()
        world[("GET", "/project/7/integrations")] = [
            {"id": 13, "name": "gx10-check-webhook", "auth_method": "hmac",
             "auth_header": CATALOG["integration"]["auth_header"],
             "template_id": 11, "auth_secret_id": None, "searchable": False}]
        with self.assertRaises(verify.VerifyError):
            self.verifier(world).check_shapes()

    def test_shapes_fail_when_task_runner_missing(self):
        world = self.world()
        world[("GET", "/project/7/users")] = []
        with self.assertRaises(verify.VerifyError):
            self.verifier(world).check_shapes()


if __name__ == "__main__":
    unittest.main()
