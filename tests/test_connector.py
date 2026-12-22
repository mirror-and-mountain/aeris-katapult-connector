import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import connector
from aeris_provisioning_helper.contracts import ContractError, validate_event, validate_request
from aeris_provisioning_helper.http import ProvisioningError


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, token, body=None):
        self.calls.append((method, url, body))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def listing(resource, rows, page=1, total_pages=1):
    return {resource: rows, "pagination": {"current_page": page, "total_pages": total_pages, "per_page": 100}}


class FakeProvider:
    def __init__(self, build_response=None, create_response=None):
        self.token = "synthetic-katapult-token-" + "x" * 40
        self.transport = FakeTransport([create_response or {}])
        self.build_response = build_response or {}
        self.verify_calls = 0
        self.find_calls = 0
        self.availability_calls = 0
        self.get_calls = []
        self.existing_vm = None

    def verify(self, profile):
        self.verify_calls += 1
        return {"verified": True}

    def find_existing_vm(self, request):
        self.find_calls += 1
        return self.existing_vm

    def ensure_vm_address_available(self, request):
        self.availability_calls += 1

    def get(self, path, query):
        self.get_calls.append((path, query))
        return self.build_response


class FakeAeris:
    def __init__(self, credential):
        self.credential = credential
        self.events = {}
        self.reported = []
        self.policy_calls = 0
        self.bootstrap_calls = 0

    def event(self, event_id):
        return self.events.get(event_id)

    def installation_policy(self, request):
        self.policy_calls += 1
        return {"request_id": request["request_id"]}

    def bootstrap_token(self, request):
        self.bootstrap_calls += 1
        return self.credential

    def report(self, event):
        self.reported.append(event)
        self.events[event["event_id"]] = event
        return {"accepted": True, "event_id": event["event_id"]}

    def inspect(self, event):
        if self.events.get(event["event_id"]) != event:
            raise ProvisioningError("event not confirmed")
        return {"accepted": True, "event": event}


class ConnectorTest(unittest.TestCase):
    def setUp(self):
        self.environment = connector.read_json(connector.ROOT / "examples" / "github-variables.json")
        self.config = connector.configuration(self.environment)
        self.profile = connector.read_json(connector.ROOT / "profiles" / (connector.PROFILES[0] + ".json"))

    def request(self, profile=None):
        return connector.request_terms(profile or self.profile, connector.PROFILES[0], self.config,
                                       "request-001", 7, "10.42.0.20/24")

    def test_both_profiles_and_organization_dedicated_mode_use_common_contract(self):
        for name in connector.PROFILES:
            profile = connector.read_json(connector.ROOT / "profiles" / (name + ".json"))
            self.assertEqual(validate_request(self.request(profile))["pool_mode"], profile["pool_mode"])
        self.profile["pool_mode"] = "dedicated-organization"
        self.assertEqual(self.request()["pool_mode"], "dedicated-organization")

    def test_missing_and_invalid_variables_fail_explicitly(self):
        for name in connector.REQUIRED_VARIABLES:
            environment = dict(self.environment)
            del environment[name]
            with self.subTest(name=name), self.assertRaises(ContractError) as caught:
                connector.configuration(environment)
            self.assertIn(name, str(caught.exception))
        for name, value in [
            ("KATAPULT_SECURITY_GROUP_IDS", "not-json"),
            ("KATAPULT_SECURITY_GROUP_IDS", "[]"),
            ("KATAPULT_SECURITY_GROUP_IDS", '["sg_one","sg_one"]'),
            ("KATAPULT_SECURITY_GROUP_IDS", '["../bad"]'),
            ("KATAPULT_ORGANIZATION_ID", "org\nbad"),
            ("AERIS_PRIVATE_SUBNET", "8.8.8.0/24"),
            ("AERIS_MANAGEMENT_CIDR", "0.0.0.0/0"),
            ("AERIS_PROTECTED_SUBNETS", '["10.42.0.0/25"]'),
            ("AERIS_SITE_ID_START", "99999"),
            ("AERIS_SITE_ID_END", "165536"),
            ("AERIS_ALLOW_PROVISIONING", "yes"),
            ("AERIS_GVISOR_RELEASE", "latest"),
            ("AERIS_URL", "https://user:secret@aeris.example.test"),
            ("SUDO_USER", "root"),
            ("SUDO_USER", "Bad User"),
            ("SUDO_USER", "$(id)"),
            ("ALLOW_ROOT_SSH_LOGIN", "yes"),
            ("ALLOW_PASSWORD_AUTH", "FALSE"),
            ("SSH_PORT", "0"),
            ("SSH_PORT", "65536"),
            ("SSH_PORT", "22\n"),
        ]:
            with self.subTest(name=name), self.assertRaises(ContractError):
                connector.configuration(dict(self.environment, **{name: value}))

    def test_guest_ssh_defaults_and_overrides_are_rendered_for_legacy_templates(self):
        for overrides, user, port, root, password in [
            ({name: "" for name in connector.SSH_DEFAULTS}, "kc-user", "22", "no", "no"),
            ({"SUDO_USER": "ops-admin", "SSH_PORT": "2222", "ALLOW_ROOT_SSH_LOGIN": "true",
              "ALLOW_PASSWORD_AUTH": "true"}, "ops-admin", "2222", "yes", "yes"),
        ]:
            with self.subTest(user=user):
                config = connector.configuration(dict(self.environment, **overrides))
                cloud = json.loads(connector.cloud_config(config, self.request()).split("\n", 1)[1])
                account = cloud["users"][0]
                self.assertEqual(account["name"], user)
                self.assertEqual(account["homedir"], "/home/" + user)
                self.assertEqual(account["sudo"], ["ALL=(ALL) NOPASSWD:ALL"])
                self.assertTrue(account["lock_passwd"])
                self.assertFalse(cloud["disable_root"])
                self.assertEqual(cloud["ssh_pwauth"], password == "yes")
                files = {entry["path"]: entry for entry in cloud["write_files"]}
                self.assertEqual(files["/etc/ssh/sshd_config.d/00-aeris-access.conf"]["content"],
                                 f"Port {port}\nPermitRootLogin {root}\n"
                                 f"PasswordAuthentication {password}\nKbdInteractiveAuthentication no\n")
                script = files["/usr/local/sbin/aeris-ssh-access.sh"]["content"]
                subprocess.run(["sh", "-n"], input=script, text=True, check=True)
                self.assertIn('/root/.ssh/authorized_keys "$home/.ssh/authorized_keys"', script)
                self.assertIn("/usr/sbin/sshd -t", script)
                self.assertIn("/usr/sbin/sshd -T", script)
                self.assertIn("systemctl restart ssh.socket ssh.service", script)
                self.assertEqual(cloud["runcmd"], [["/usr/local/sbin/aeris-ssh-access.sh"]])
        config = connector.configuration(dict(self.environment, SSH_PORT=str(self.profile["worker"]["api_port"])))
        with self.assertRaisesRegex(ContractError, "worker API port"):
            connector.request_terms(self.profile, connector.PROFILES[0], config, "request-001", 7, "10.42.0.20/24")

    def test_profile_and_address_validation_precede_provider_calls(self):
        for key, value in [
            ("schema_version", True), ("unknown", "value"),
            ("system_disk_gb", 1), ("system_disk_gb", True),
            ("worker", dict(self.profile["worker"], site_disk_mb=80000)),
            ("worker", dict(self.profile["worker"], site_cpu_millis=0)),
        ]:
            with self.subTest(key=key), self.assertRaises(ContractError):
                self.request(dict(self.profile, **{key: value}))
        with self.assertRaises(ContractError):
            connector.request_terms(self.profile, connector.PROFILES[0], self.config, "request", 7, "10.43.0.20/24")

    def test_portal_release_snapshot_overrides_connector_defaults(self):
        release = {
            "worker_version": "v1.0.1",
            "runtime_version": "v1.0.2",
            "runtime_reference": "ghcr.io/mirror-and-mountain/aeris-worker-release@sha256:" + "b" * 64,
        }
        portal_config = dict(self.config, AERIS_WORKER_VERSION="", AERIS_RUNTIME_VERSION="",
                             AERIS_RUNTIME_REFERENCE="")
        request = connector.request_terms(dict(self.profile, releases=release), connector.PROFILES[0],
                                          portal_config, "request-001", 7, "10.42.0.20/24")
        self.assertEqual(request["worker"]["version"], "v1.0.1")
        self.assertEqual(request["worker"]["runtime_version"], "v1.0.2")
        self.assertEqual(request["worker"]["runtime_reference"], release["runtime_reference"])
        with self.assertRaises(ContractError):
            connector.request_terms(dict(self.profile, releases=dict(release, unexpected=True)),
                                    connector.PROFILES[0], self.config, "request-001", 7, "10.42.0.20/24")
        with self.assertRaisesRegex(ContractError, "portal profile"):
            connector.request_terms(self.profile, connector.PROFILES[0], portal_config,
                                    "request-001", 7, "10.42.0.20/24")

    def test_vm_spec_references_existing_network_groups_at_creation_without_public_allocation(self):
        plan = connector.deployment_plan(self.profile, self.config, self.request())
        xml = ET.fromstring(plan["create"]["body"]["xml"])
        self.assertEqual(xml.find("NetworkInterfaces/NetworkInterface/VirtualNetwork").text, self.config["KATAPULT_VIRTUAL_NETWORK_ID"])
        self.assertEqual([item.text for item in xml.findall("SecurityGroups/SecurityGroup")], self.config["security_group_ids"])
        self.assertEqual(len(xml.findall("NetworkInterfaces/NetworkInterface")), 1)
        self.assertEqual(xml.findall(".//Network"), [])
        self.assertEqual(xml.findall(".//IPAddressAllocation"), [])
        cloud = xml.findtext("CloudInit/UserData")
        self.assertTrue(cloud.startswith("#cloud-config\n"))
        script = json.loads(cloud.split("\n", 1)[1])["bootcmd"][0][2]
        self.assertIn("10.42.0.20/24", script)
        self.assertIn('"dhcp4": false', script)
        self.assertIn("10.42.0.1", script)
        self.assertEqual(xml.findtext("DiskTemplate/Version"), "1")
        self.assertEqual(xml.find("DiskTemplate/Version").get("by"), "number")
        self.assertEqual(xml.findtext("AuthorizedKeys/SSHKeys/SSHKey"), "sshkey_DEMO_ONLY")
        self.assertNotIn("cloud_init", plan["create"]["body"])
        self.assertIs(plan["live_deployment_enabled"], False)
        self.assertIn("requirements", plan)
        self.assertNotIn("blocked_until", plan)
        self.assertTrue(plan["create"]["url"].endswith("/build_from_spec"))
        self.assertEqual(set(plan["create"]["body"]), {"organization", "xml", "annotations"})

    def test_bootstrap_user_data_is_bound_to_aeris_and_never_written_to_preview_files(self):
        request = self.request()
        credential = {
            "contract_version": 1, "request_id": request["request_id"],
            "bootstrap_token": "a" * 64,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
            "bundle_url": self.config["AERIS_URL"] + "/api/v1/infrastructure/provisioning/worker-bundle",
        }
        plan = connector.deployment_plan(self.profile, self.config, request, credential)
        self.assertIs(plan["contains_bootstrap_credential"], True)
        self.assertIs(plan["live_deployment_enabled"], True)
        xml = ET.fromstring(plan["create"]["body"]["xml"])
        cloud = json.loads(xml.findtext("CloudInit/UserData").split("\n", 1)[1])
        self.assertEqual(cloud["runcmd"], [["sh", "-c",
                                         "/usr/local/sbin/aeris-ssh-access.sh && /usr/local/sbin/aeris-bootstrap.sh"]])
        files = {entry["path"]: entry for entry in cloud["write_files"]}
        self.assertEqual(files["/usr/local/sbin/aeris-bootstrap.sh"]["permissions"], "0700")
        bootstrap = files["/usr/local/sbin/aeris-bootstrap.sh"]["content"]
        self.assertIn('token=' + credential["bootstrap_token"], bootstrap)
        subprocess.run(["sh", "-n"], input=bootstrap, text=True, check=True)
        downloader = bootstrap.split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        compile(downloader, "<bootstrap-downloader>", "exec")
        self.assertIn("--network-uplinks", bootstrap)
        self.assertIn("--network-protected-subnets 10.42.0.0/24", bootstrap)
        self.assertIn("--site-id-start 1000000", bootstrap)
        self.assertIn("--site-id-end 1065535", bootstrap)
        self.assertIn("export HOME=/root", bootstrap)
        self.assertIn("apt-get install -y --no-install-recommends", bootstrap)
        self.assertIn("docker.io docker-compose-v2 nftables python3 tar git golang-go", bootstrap)
        self.assertIn("20251208.0", bootstrap)
        self.assertIn("sha512sum --check runsc.sha512", bootstrap)
        self.assertIn('cd "$work"\n"$work/install.sh"', bootstrap)
        self.assertIn("work=$(mktemp -d /var/lib/aeris-bootstrap.XXXXXX)", bootstrap)
        self.assertNotIn("/run/aeris-bootstrap", bootstrap)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(ContractError, "cannot be written"):
                connector.write_outputs(plan, Path(directory) / "preview", None)
            self.assertFalse((Path(directory) / "preview").exists())
        for invalid in (
            dict(credential, request_id="other"),
            dict(credential, bootstrap_token="bad"),
            dict(credential, expires_at="invalid"),
            dict(credential, bundle_url="https://attacker.example.test/api/v1/infrastructure/provisioning/worker-bundle"),
            dict(credential, bundle_url=self.config["AERIS_URL"] + "/unexpected"),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ContractError):
                connector.bootstrap_user_data(self.config, request, invalid)

    def test_bootstrap_credential_uses_run_scoped_oidc_and_validated_response(self):
        request = self.request()
        request["request_id"] = "12345678-2222-4333-8444-555555555555"
        response = {
            "contract_version": 1, "request_id": request["request_id"],
            "bootstrap_token": "a" * 64,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
            "bundle_url": self.config["AERIS_URL"] + "/api/v1/infrastructure/provisioning/worker-bundle",
        }
        oidc_environment = {
            "ACTIONS_ID_TOKEN_REQUEST_URL": "https://pipelines.actions.githubusercontent.com/token",
            "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "synthetic-github-request-token",
        }
        transport = FakeTransport([{"value": "header.payload.signature"}, response])
        self.assertEqual(connector.obtain_bootstrap_credential(
            self.config, request, oidc_environment, transport,
        ), response)
        self.assertEqual(transport.calls[0][0], "GET")
        self.assertIn("audience=aeris-provisioning%3A" + request["request_id"], transport.calls[0][1])
        self.assertEqual(transport.calls[1][0], "POST")
        self.assertTrue(transport.calls[1][1].endswith("/bootstrap-token"))

    def test_live_provisioning_reports_creation_only_after_build_completion(self):
        request = self.request()
        credential = {
            "contract_version": 1, "request_id": request["request_id"],
            "bootstrap_token": "a" * 64,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
            "bundle_url": self.config["AERIS_URL"] + "/api/v1/infrastructure/provisioning/worker-bundle",
        }
        config = dict(self.config, AERIS_ALLOW_PROVISIONING="true")
        server = {"id": "vm_001", "hostname": connector.worker_hostname(request["request_id"])}
        provider = FakeProvider(
            build_response={"virtual_machine_build": {
                "id": "build_001", "state": "complete", "virtual_machine": server,
            }},
            create_response={"virtual_machine_build": {"id": "build_001", "state": "pending"},
                             "task": {"id": "task_001"}},
        )
        aeris = FakeAeris(credential)

        result = connector.provision_worker(self.profile, config, request, provider, aeris, sleep=lambda _: None)

        self.assertEqual(result["provider_server_id"], "vm_001")
        self.assertEqual(result["provider_build_id"], "build_001")
        self.assertFalse(result["reconciled"])
        self.assertEqual([event["phase"] for event in aeris.reported],
                         ["requested", "infrastructure_created"])
        self.assertEqual(provider.transport.calls[0][0], "POST")
        self.assertEqual(provider.get_calls[0][1], {"virtual_machine_build[id]": "build_001"})

    def test_ambiguous_create_is_reported_uncertain_and_never_retried(self):
        request = self.request()
        credential = {
            "contract_version": 1, "request_id": request["request_id"],
            "bootstrap_token": "a" * 64,
            "expires_at": (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat(),
            "bundle_url": self.config["AERIS_URL"] + "/api/v1/infrastructure/provisioning/worker-bundle",
        }
        provider = FakeProvider(create_response=ProvisioningError("response lost"))
        aeris = FakeAeris(credential)

        with self.assertRaisesRegex(ProvisioningError, "response lost"):
            connector.provision_worker(self.profile, dict(self.config, AERIS_ALLOW_PROVISIONING="true"),
                                       request, provider, aeris)

        self.assertEqual([event["phase"] for event in aeris.reported], ["requested", "uncertain"])
        self.assertEqual(aeris.reported[-1]["error_code"], "create_unconfirmed")
        self.assertEqual(len(provider.transport.calls), 1)

    def test_rerun_after_request_marker_fails_closed_when_server_is_not_visible(self):
        request = self.request()
        credential = {"unused": True}
        provider = FakeProvider()
        aeris = FakeAeris(credential)
        requested = connector.make_event(request, "requested", "katapult")
        aeris.events[requested["event_id"]] = requested

        with self.assertRaisesRegex(ProvisioningError, "inspect Katapult"):
            connector.provision_worker(self.profile, dict(self.config, AERIS_ALLOW_PROVISIONING="true"),
                                       request, provider, aeris)

        self.assertEqual([event["phase"] for event in aeris.reported], ["uncertain"])
        self.assertEqual(provider.transport.calls, [])

    def test_rerun_reconciles_annotated_server_without_submitting_create(self):
        request = self.request()
        provider = FakeProvider()
        provider.existing_vm = {"id": "vm_001", "hostname": connector.worker_hostname(request["request_id"])}
        aeris = FakeAeris({"unused": True})
        requested = connector.make_event(request, "requested", "katapult")
        aeris.events[requested["event_id"]] = requested

        result = connector.provision_worker(self.profile, dict(self.config, AERIS_ALLOW_PROVISIONING="true"),
                                            request, provider, aeris)

        self.assertTrue(result["reconciled"])
        self.assertEqual(result["provider_server_id"], "vm_001")
        self.assertEqual([event["phase"] for event in aeris.reported], ["infrastructure_created"])
        self.assertEqual(provider.transport.calls, [])

    def test_existing_created_event_and_safety_gate_prevent_provider_calls(self):
        request = self.request()
        provider = FakeProvider()
        aeris = FakeAeris({"unused": True})
        created = connector.make_event(request, "infrastructure_created", "katapult", "vm_001", "build_001")
        aeris.events[created["event_id"]] = created
        result = connector.provision_worker(self.profile, dict(self.config, AERIS_ALLOW_PROVISIONING="true"),
                                            request, provider, aeris)
        self.assertTrue(result["reconciled"])
        self.assertEqual(provider.verify_calls, 0)

        disabled = FakeProvider()
        with self.assertRaisesRegex(ContractError, "AERIS_ALLOW_PROVISIONING=true"):
            connector.provision_worker(self.profile, self.config, request, disabled, aeris)
        self.assertEqual(disabled.verify_calls, 0)

    def test_xml_escapes_operator_template_and_package_values(self):
        config = dict(self.config, KATAPULT_PACKAGE="package&one", KATAPULT_UBUNTU_TEMPLATE="template<one>")
        xml = ET.fromstring(connector.vm_spec(self.profile, config, self.request()))
        self.assertEqual(xml.find("Resources/Package").text, "package&one")
        self.assertEqual(xml.find("DiskTemplate/DiskTemplate").text, "template<one>")

    def test_demo_and_render_never_call_cloud_or_report_false_creation(self):
        with tempfile.TemporaryDirectory() as directory:
            for command in ("demo", "render"):
                output = Path(directory) / command
                stdout = io.StringIO()
                with patch.dict(os.environ, self.environment, clear=True), \
                        patch.object(connector, "Preflight", side_effect=AssertionError("No provider calls")), \
                        redirect_stdout(stdout):
                    self.assertEqual(connector.main([
                        command, "--out", str(output), "--request-id", "request-001",
                        "--pool-id", "1", "--private-address", "10.42.0.20/24",
                    ]), 0)
                self.assertIs(json.loads(stdout.getvalue())["cloud_requests_sent"], False)
                event = validate_event(json.loads((output / "infrastructure-event.json").read_text()))
                self.assertEqual(event["phase"], "infrastructure_created" if command == "demo" else "requested")
                if command == "render":
                    self.assertNotIn("provider_server_id", event)
                self.assertEqual(validate_request(json.loads((output / "request.json").read_text()))["pool_id"], 1)
                ET.fromstring((output / "vm-spec.xml").read_text())

    def test_portal_profile_is_bound_to_pool_and_limited_to_preparation(self):
        profile = dict(self.profile, worker=dict(self.profile["worker"], site_memory_mb=3072))
        arguments = ["--profile", "portal-7", "--profile-json", json.dumps(profile),
                     "--pool-mode", "shared", "--request-id", "request-001",
                     "--pool-id", "1", "--private-address", "10.42.0.20/24"]
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, self.environment, clear=True), redirect_stdout(io.StringIO()):
                self.assertEqual(connector.main(["render", *arguments, "--out", directory]), 0)
            request = json.loads((Path(directory) / "request.json").read_text())
            self.assertEqual(request["profile"], "portal-7")
            self.assertEqual(request["worker"]["site_memory_mb"], 3072)
            for command, args in [
                ("render", arguments[:-8] + ["--pool-mode", "dedicated-site", *arguments[-6:]]),
                ("create-test-vm", arguments),
                ("render", ["--profile", "../bad", *arguments[2:]]),
                ("render", arguments[:3] + ['{"schema_version": 1, "secret": "not-allowed"}'] + arguments[4:]),
            ]:
                with self.subTest(command=command, args=args), patch.dict(os.environ, self.environment, clear=True), \
                        patch.object(connector, "Preflight", side_effect=AssertionError("No provider calls")), \
                        redirect_stderr(io.StringIO()):
                    self.assertEqual(connector.main([command, *args, "--out", directory]), 1)

    def test_missing_config_and_demo_identifiers_block_preflight_before_client_creation(self):
        for environment in ({}, self.environment):
            errors = io.StringIO()
            with patch.dict(os.environ, environment, clear=True), \
                    patch.object(connector, "Preflight", side_effect=AssertionError("No provider calls")), \
                    redirect_stderr(errors):
                self.assertEqual(connector.main([
                    "preflight", "--request-id", "request-001", "--pool-id", "1",
                    "--private-address", "10.42.0.20/24",
                ]), 1)
            self.assertIn("Error:", errors.getvalue())

    def test_normal_render_requires_explicit_terms_not_demo_defaults(self):
        errors = io.StringIO()
        with patch.dict(os.environ, self.environment, clear=True), \
                patch.object(connector, "write_outputs", side_effect=AssertionError("No outputs on invalid terms")), \
                redirect_stderr(errors):
            self.assertEqual(connector.main(["render"]), 1)
        self.assertIn("explicitly reserved", errors.getvalue())

    def preflight_responses(self, inbound=False):
        return [
            listing("virtual_networks", [{"id": self.config["KATAPULT_VIRTUAL_NETWORK_ID"],
                                         "data_center": {"id": self.config["KATAPULT_DATA_CENTER_ID"]}}]),
            listing("security_groups", [{"id": self.config["security_group_ids"][0]}]),
            {"security_group": {"id": self.config["security_group_ids"][0], "allow_all_inbound": inbound}},
            listing("virtual_machine_packages", [{"id": "pkg", "permalink": self.config["KATAPULT_PACKAGE"],
                    "cpu_cores": 4, "memory_in_gb": 8, "storage_in_gb": 100}]),
            {"disk_template": {"id": "template", "name": "Ubuntu 24.04 LTS",
                               "permalink": self.config["KATAPULT_UBUNTU_TEMPLATE"]}},
            listing("disk_template_versions", [{"id": "version", "number": 1, "stable": True, "size_in_gb": 8}]),
        ]

    def test_preflight_is_read_only_and_checks_organization_network_location_and_groups(self):
        transport = FakeTransport(self.preflight_responses())
        result = connector.Preflight(self.config, "synthetic-test-token-" + "x" * 40, transport).verify(self.profile)
        self.assertIs(result["read_only"], True)
        self.assertIs(result["verified"], True)
        for method, url, body in transport.calls:
            self.assertEqual(method, "GET")
            self.assertEqual(urlsplit(url).netloc, "api.katapult.io")
            self.assertIsNone(body)
        self.assertEqual(parse_qs(urlsplit(transport.calls[0][1]).query)["organization[id]"],
                         [self.config["KATAPULT_ORGANIZATION_ID"]])

    def test_existing_request_lookup_and_address_conflicts_are_read_only(self):
        request = self.request()
        token = "synthetic-test-token-" + "x" * 40
        matching = {"id": "vm_001", "hostname": connector.worker_hostname(request["request_id"])}
        transport = FakeTransport([listing("virtual_machines", [matching])])
        provider = connector.Preflight(self.config, token, transport)
        self.assertEqual(provider.find_existing_vm(request), matching)
        self.assertIn("annotations%5B%5D%5Bkey%5D=aeris.request_id", transport.calls[0][1])
        self.assertIn("annotations%5B%5D%5Bvalue%5D=request-001", transport.calls[0][1])

        used_address = {"id": "vm_002", "hostname": "another-worker",
                        "ip_addresses": [{"address": "10.42.0.20"}]}
        provider = connector.Preflight(self.config, token, FakeTransport([listing("virtual_machines", [used_address])]))
        with self.assertRaisesRegex(ProvisioningError, "already assigned"):
            provider.ensure_vm_address_available(request)

        used_hostname = {"id": "vm_003", "hostname": connector.worker_hostname(request["request_id"]),
                         "ip_addresses": []}
        provider = connector.Preflight(self.config, token, FakeTransport([listing("virtual_machines", [used_hostname])]))
        with self.assertRaisesRegex(ProvisioningError, "worker hostname"):
            provider.ensure_vm_address_available(request)

    def test_vm_discovery_accepts_an_empty_first_page_with_zero_total_pages(self):
        response = listing("virtual_machines", [], total_pages=0)
        transport = FakeTransport([response, response])
        provider = connector.Preflight(self.config, "test", transport)
        request = self.request()

        self.assertIsNone(provider.find_existing_vm(request))
        provider.ensure_vm_address_available(request)
        self.assertEqual(len(transport.calls), 2)

    def test_preflight_fails_closed_for_wrong_location_missing_membership_or_open_group(self):
        responses = self.preflight_responses()
        responses[0]["virtual_networks"][0]["data_center"]["id"] = "other_dc"
        with self.assertRaises(ProvisioningError):
            connector.Preflight(self.config, "test", FakeTransport(responses)).verify(self.profile)
        responses = self.preflight_responses()
        responses[1]["security_groups"] = []
        with self.assertRaises(ProvisioningError):
            connector.Preflight(self.config, "test", FakeTransport(responses)).verify(self.profile)
        for inbound in (True, None, "false", 0):
            with self.subTest(inbound=inbound), self.assertRaises(ProvisioningError):
                connector.Preflight(self.config, "test", FakeTransport(self.preflight_responses(inbound))).verify(self.profile)

    def test_discovery_paginates_and_rejects_malformed_or_unbounded_results(self):
        responses = self.preflight_responses()
        responses.insert(0, listing("virtual_networks", [], page=1, total_pages=2))
        responses[1]["pagination"] = {"current_page": 2, "total_pages": 2, "per_page": 100}
        transport = FakeTransport(responses)
        self.assertIs(connector.Preflight(self.config, "test", transport).verify(self.profile)["verified"], True)
        self.assertEqual(parse_qs(urlsplit(transport.calls[1][1]).query)["page"], ["2"])
        for response in (
            {"virtual_networks": []},
            listing("virtual_networks", [], page=2),
            listing("virtual_networks", [], total_pages=False),
            listing("virtual_networks", [], total_pages=-1),
            listing("virtual_networks", [{"id": "network"}], total_pages=0),
            listing("virtual_networks", ["not-a-resource"]),
        ):
            with self.subTest(response=response), self.assertRaises(ProvisioningError):
                connector.Preflight(self.config, "test", FakeTransport([response])).organization_resources("virtual_networks")
        responses = [
            listing("virtual_networks", [{"id": "network"}], total_pages=2),
            listing("virtual_networks", [], page=2, total_pages=0),
        ]
        with self.assertRaisesRegex(ProvisioningError, "invalid page counts"):
            connector.Preflight(self.config, "test", FakeTransport(responses)).organization_resources("virtual_networks")
        responses = [listing("virtual_networks", [], page=page, total_pages=101) for page in range(1, 101)]
        transport = FakeTransport(responses)
        with self.assertRaises(ProvisioningError):
            connector.Preflight(self.config, "test", transport).organization_resources("virtual_networks")
        self.assertEqual(len(transport.calls), 100)

    def test_large_set_pagination_uses_provider_actual_page_size(self):
        responses = [
            listing("security_groups", [{"id": "sg_one"}], page=1, total_pages=None),
            listing("security_groups", [], page=2, total_pages=None),
        ]
        for response in responses:
            response["pagination"]["per_page"] = 1
        transport = FakeTransport(responses)
        rows = connector.Preflight(self.config, "test", transport).organization_resources("security_groups")
        self.assertEqual(rows, [{"id": "sg_one"}])
        self.assertEqual(len(transport.calls), 2)


    def test_template_version_package_headroom_and_gateway_conflicts(self):
        for index, key, value in [(3, "cpu_cores", 2), (5, "stable", False), (5, "number", 2)]:
            responses = self.preflight_responses()
            resource = "virtual_machine_packages" if index == 3 else "disk_template_versions"
            responses[index][resource][0][key] = value
            with self.assertRaises(ProvisioningError):
                connector.Preflight(self.config, "test", FakeTransport(responses)).verify(self.profile)
        self.config["AERIS_PRIVATE_GATEWAY"] = "10.42.0.20"
        with self.assertRaises(ContractError):
            self.request()

    def test_preflight_uses_worker_host_overhead_boundaries(self):
        for cores, ram, cpu_limit, memory_limit in ((4, 8, 3600, 7373), (1, 1, 750, 768)):
            profile = dict(self.profile, worker=dict(self.profile["worker"], site_cpu_millis=cpu_limit, site_memory_mb=memory_limit))
            responses = self.preflight_responses()
            responses[3]["virtual_machine_packages"][0].update(cpu_cores=cores, memory_in_gb=ram)
            connector.Preflight(self.config, "test", FakeTransport(responses)).verify(profile)
            for field, value in (("site_cpu_millis", cpu_limit + 1), ("site_memory_mb", memory_limit + 1)):
                with self.subTest(cores=cores, field=field), self.assertRaises(ProvisioningError):
                    excessive = dict(profile, worker=dict(profile["worker"], **{field: value}))
                    responses = self.preflight_responses()
                    responses[3]["virtual_machine_packages"][0].update(cpu_cores=cores, memory_in_gb=ram)
                    connector.Preflight(self.config, "test", FakeTransport(responses)).verify(excessive)

    def test_build_replay_resume_and_address_reservation(self):
        request = self.request()
        plan = connector.deployment_plan(self.profile, self.config, request)
        complete = {"virtual_machine_build": {"id": "build", "state": "complete", "virtual_machine": {
            "id": "vm", "hostname": connector.worker_hostname(request["request_id"])}}}
        transport = FakeTransport([{"virtual_machine_build": {"id": "build"}, "task": {"id": "task"}},
                                   complete, complete, complete])
        client = connector.Preflight(self.config, "test", transport)
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "state.db"
            for create in (True, False, True):
                result = connector.provision(client, plan, db, create=create)
                self.assertEqual(result["vm_id"], "vm")
                self.assertFalse(result["guest_network_verified"])
            request["request_id"] = "other"
            with self.assertRaisesRegex(ProvisioningError, "already reserved"):
                connector.provision(client, plan, db, create=True)
        self.assertEqual([call[0] for call in transport.calls], ["POST", "GET", "GET", "GET"])

    def test_billable_build_requires_confirmation_and_persistent_host_before_io(self):
        environment = {k: v.replace("DEMO_ONLY", "example") for k, v in self.environment.items()}
        args = ["create-test-vm", "--request-id", "one", "--pool-id", "1", "--private-address", "10.42.0.20/24"]
        with patch.dict(os.environ, environment, clear=True), patch.object(connector.Preflight, "verify") as verify, \
                redirect_stderr(io.StringIO()):
            self.assertEqual(connector.main(args), 1)
            os.environ["GITHUB_ACTIONS"] = "true"
            self.assertEqual(connector.main(args + ["--confirm-billable-request", "one"]), 1)
            verify.assert_not_called()

    def test_uncertain_creation_never_reposts(self):
        plan = connector.deployment_plan(self.profile, self.config, self.request())
        transport = FakeTransport([{}])
        client = connector.Preflight(self.config, "test", transport)
        with tempfile.TemporaryDirectory() as directory:
            for create in (True, False, True):
                with self.assertRaisesRegex(ProvisioningError, "Unknown create outcome"):
                    connector.provision(client, plan, Path(directory) / "state.db", create=create)
        self.assertEqual(len(transport.calls), 1)


if __name__ == "__main__":
    unittest.main()
