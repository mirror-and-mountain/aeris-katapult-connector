#!/usr/bin/env python3
"""Prepare private Katapult workers or explicitly create one infrastructure-only test VM."""

import argparse
import ipaddress
import json
import os
import re
import shlex
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from aeris_provisioning_helper.contracts import (
    ContractError, MODES, https_url, identifier, make_event, positive_integer,
    private_address, private_subnet, validate_request, worker_endpoint, worker_hostname,
)
from aeris_provisioning_helper.http import (
    AerisClient, ProvisioningError, Transport, github_oidc_token,
)
from test_vm import provision

ROOT = Path(__file__).resolve().parents[1]
API = "https://api.katapult.io/core/v1"
PROFILES = ("krystal-ubuntu-shared", "krystal-ubuntu-dedicated", "krystal-ubuntu-organization")
REQUIRED_VARIABLES = (
    "AERIS_URL", "KATAPULT_ORGANIZATION_ID", "KATAPULT_DATA_CENTER_ID",
    "KATAPULT_VIRTUAL_NETWORK_ID", "KATAPULT_SECURITY_GROUP_IDS",
    "KATAPULT_UBUNTU_TEMPLATE", "KATAPULT_PACKAGE", "AERIS_PRIVATE_SUBNET",
    "KATAPULT_UBUNTU_VERSION", "KATAPULT_SSH_KEY_ID",
    "AERIS_PRIVATE_GATEWAY", "AERIS_PRIVATE_DNS",
    "AERIS_MANAGEMENT_CIDR", "AERIS_WORKER_VERSION", "AERIS_RUNTIME_VERSION",
    "AERIS_RUNTIME_REFERENCE", "AERIS_PROTECTED_SUBNETS",
    "AERIS_SITE_ID_START", "AERIS_SITE_ID_END",
)


def read_json(path):
    """Read local configuration."""
    return json.loads(path.read_text(encoding="utf-8"))


def configuration(environment):
    """Load required GitHub Variables, never provider credentials."""
    missing = [name for name in REQUIRED_VARIABLES if not environment.get(name)]
    if missing:
        raise ContractError("Missing GitHub Variables: " + ", ".join(missing))
    values = {name: environment[name] for name in REQUIRED_VARIABLES}
    for name, value in values.items():
        if not isinstance(value, str) or value != value.strip() or any(ord(char) < 32 for char in value):
            raise ContractError(f"{name} must be a string without surrounding whitespace/control characters.")
    https_url(values["AERIS_URL"], base=True)
    identifier(values["KATAPULT_SSH_KEY_ID"], "KATAPULT_SSH_KEY_ID")
    if not re.fullmatch(r"[1-9][0-9]{0,8}", values["KATAPULT_UBUNTU_VERSION"]):
        raise ContractError("KATAPULT_UBUNTU_VERSION must be a stable template version number.")
    for name in ("KATAPULT_ORGANIZATION_ID", "KATAPULT_DATA_CENTER_ID", "KATAPULT_VIRTUAL_NETWORK_ID"):
        identifier(values[name], name)
    subnet = private_subnet(values["AERIS_PRIVATE_SUBNET"])
    private_address(f"{values['AERIS_PRIVATE_GATEWAY']}/{subnet.prefixlen}", str(subnet))
    private_subnet(str(ipaddress.IPv4Address(values["AERIS_PRIVATE_DNS"])) + "/32")
    management_cidr = private_subnet(values["AERIS_MANAGEMENT_CIDR"])
    try:
        protected_subnets = json.loads(values["AERIS_PROTECTED_SUBNETS"])
    except ValueError:
        raise ContractError("AERIS_PROTECTED_SUBNETS must be a JSON array of private IPv4 subnets.") from None
    if not isinstance(protected_subnets, list) or not 1 <= len(protected_subnets) <= 32:
        raise ContractError("Supply 1-32 protected private IPv4 subnets.")
    protected_networks = [private_subnet(value) for value in protected_subnets]
    if len(set(protected_networks)) != len(protected_networks):
        raise ContractError("Protected subnets must be distinct.")
    if any(not any(required.subnet_of(protected) for protected in protected_networks)
           for required in (subnet, management_cidr)):
        raise ContractError("Protected subnets must include the worker and management networks.")
    values["protected_subnets"] = [str(network) for network in protected_networks]
    for name in ("AERIS_SITE_ID_START", "AERIS_SITE_ID_END"):
        if not re.fullmatch(r"[1-9][0-9]{5,9}", values[name]):
            raise ContractError(f"{name} must be a decimal UID/GID value of at least 100000.")
    site_id_start = int(values["AERIS_SITE_ID_START"])
    site_id_end = int(values["AERIS_SITE_ID_END"])
    if site_id_start < 100000 or site_id_end < site_id_start \
            or site_id_end - site_id_start > 65535 or site_id_end > (1 << 31) - 1:
        raise ContractError("The site UID/GID range must contain at most 65536 IDs and fit the supported range.")
    try:
        groups = json.loads(values["KATAPULT_SECURITY_GROUP_IDS"])
    except ValueError:
        raise ContractError("KATAPULT_SECURITY_GROUP_IDS must be a JSON array of existing IDs.") from None
    if not isinstance(groups, list) or not 1 <= len(groups) <= 20:
        raise ContractError("Supply 1-20 existing security-group IDs.")
    for group in groups:
        identifier(group, "security_group_id")
    if len(set(groups)) != len(groups):
        raise ContractError("Security-group IDs must be distinct.")
    values["security_group_ids"] = groups
    return values


def request_terms(profile, name, config, request_id, pool_id, address):
    """Bind operator profile defaults and GitHub releases to a common request."""
    if not isinstance(profile, dict) or set(profile) != {
        "schema_version", "pool_mode", "system_disk_gb", "worker"
    } or type(profile["schema_version"]) is not int or profile["schema_version"] != 1:
        raise ContractError("Unsupported profile schema.")
    if profile["pool_mode"] not in MODES:
        raise ContractError("Unsupported profile pool mode.")
    positive_integer(profile["system_disk_gb"], "system_disk_gb")
    if profile["system_disk_gb"] < 10:
        raise ContractError("The system disk must be at least 10 GB.")
    worker = profile["worker"]
    if not isinstance(worker, dict) or set(worker) != {
        "api_port", "site_cpu_millis", "site_memory_mb", "site_disk_mb"
    }:
        raise ContractError("Unsupported profile worker fields.")
    worker = dict(worker, version=config["AERIS_WORKER_VERSION"],
                  runtime_version=config["AERIS_RUNTIME_VERSION"],
                  runtime_reference=config["AERIS_RUNTIME_REFERENCE"])
    if type(worker["site_disk_mb"]) is not int or worker["site_disk_mb"] >= profile["system_disk_gb"] * 1000:
        raise ContractError("Site disk allowance must leave space on the system disk for the host.")
    host = private_address(address, config["AERIS_PRIVATE_SUBNET"])
    if str(host.ip) in (config["AERIS_PRIVATE_GATEWAY"], config["AERIS_PRIVATE_DNS"]):
        raise ContractError("The reserved worker address conflicts with the gateway or DNS.")
    return validate_request({
        "contract_version": 1, "request_id": request_id, "pool_id": pool_id,
        "profile": name, "pool_mode": profile["pool_mode"], "private_address": address,
        "ubuntu_lts": "24.04", "worker": worker,
    })


def bootstrap_user_data(config, request, credential):
    """Fetch and install the single-use bundle without printing or persisting credentials."""
    if not isinstance(credential, dict) or set(credential) != {
        "contract_version", "request_id", "bootstrap_token", "expires_at", "bundle_url"
    } or type(credential["contract_version"]) is not int or credential["contract_version"] != 1 \
            or credential["request_id"] != request["request_id"] \
            or not isinstance(credential.get("bootstrap_token"), str) \
            or not re.fullmatch(r"[a-f0-9]{64}", credential["bootstrap_token"]):
        raise ContractError("A request-bound bootstrap credential is required.")
    try:
        expires_at = datetime.fromisoformat(credential["expires_at"].replace("Z", "+00:00"))
        if expires_at.tzinfo is None or expires_at.astimezone(timezone.utc) <= datetime.now(timezone.utc):
            raise ValueError
    except (AttributeError, TypeError, ValueError):
        raise ContractError("The bootstrap credential must have a valid future expiry.") from None
    bundle_url = https_url(credential.get("bundle_url"))
    aeris_origin = urlsplit(config["AERIS_URL"])
    bundle_parts = urlsplit(bundle_url)
    if (bundle_parts.scheme, bundle_parts.hostname, bundle_parts.port or 443) != (
        aeris_origin.scheme, aeris_origin.hostname, aeris_origin.port or 443
    ) or bundle_parts.path != "/api/v1/infrastructure/provisioning/worker-bundle" or bundle_parts.query:
        raise ContractError("The worker bundle URL must be the configured Aeris endpoint.")
    protected = ",".join(config["protected_subnets"])
    script = f"""#!/bin/sh
set -eu
umask 077
work=$(mktemp -d /run/aeris-bootstrap.XXXXXX)
trap 'rm -rf "$work"; rm -f /usr/local/sbin/aeris-bootstrap.sh' EXIT
token={shlex.quote(credential["bootstrap_token"])}
bundle_url={shlex.quote(bundle_url)}
AERIS_BOOTSTRAP_TOKEN="$token" AERIS_BUNDLE_URL="$bundle_url" \\
python3 - "$work/worker.tar.gz" <<'PY'
import os
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

token = os.environ["AERIS_BOOTSTRAP_TOKEN"]
url = os.environ["AERIS_BUNDLE_URL"]
archive_path = sys.argv[1]
opener = build_opener(NoRedirect())
deadline = time.monotonic() + 1080
for _ in range(120):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        break
    try:
        with opener.open(Request(url, headers={{"Authorization": "Bearer " + token}}), timeout=min(60, remaining)) as response:
            if response.status == 202:
                retry = True
            elif response.status != 200:
                sys.stderr.write("Aeris bundle request failed (HTTP %d).\\n" % response.status)
                sys.exit(1)
            else:
                contents = response.read(25165825)
                if len(contents) > 25165824:
                    sys.stderr.write("Aeris worker bundle exceeds the supported size.\\n")
                    sys.exit(1)
                with open(archive_path, "xb") as archive:
                    archive.write(contents)
                sys.exit(0)
    except HTTPError as error:
        if error.code == 202:
            retry = True
        else:
            sys.stderr.write("Aeris bundle request failed (HTTP %d).\\n" % error.code)
            sys.exit(1)
    except (URLError, TimeoutError, OSError):
        sys.stderr.write("Aeris bundle request failed before a response was received.\\n")
        sys.exit(1)
    if retry:
        time.sleep(min(10, max(0, deadline - time.monotonic())))
sys.stderr.write("Aeris worker bundle was not ready before the credential expired.\\n")
sys.exit(1)
PY
[ -s "$work/worker.tar.gz" ] || {{ echo "Aeris worker bundle was not ready before the credential expired." >&2; exit 1; }}
size=$(wc -c < "$work/worker.tar.gz")
[ "$size" -le 25165824 ] || {{ echo "Aeris worker bundle exceeds the supported size." >&2; exit 1; }}
tar -tzf "$work/worker.tar.gz" >/dev/null 2>&1 || {{ echo "Aeris worker bundle is invalid." >&2; exit 1; }}
tar -xzf "$work/worker.tar.gz" -C "$work"
set -- /sys/class/net/*/device
[ "$#" -eq 1 ] && [ -e "$1" ] || {{ echo "Expected one hardware network uplink." >&2; exit 1; }}
uplink=$(basename "$(dirname "$1")")
"$work/install.sh" --unattended \\
    --network-uplinks "$uplink" \\
    --network-protected-subnets {shlex.quote(protected)} \\
    --site-id-start {shlex.quote(config["AERIS_SITE_ID_START"])} \\
    --site-id-end {shlex.quote(config["AERIS_SITE_ID_END"])}
"""
    return script


def obtain_bootstrap_credential(config, request, environment=None, transport=None):
    """Use run-scoped GitHub OIDC identity; never expose the returned token to output files."""
    identity = github_oidc_token(
        request["request_id"], environment if environment is not None else os.environ, transport,
    )
    return AerisClient(config["AERIS_URL"], identity, transport).bootstrap_token(request)


def cloud_config(config, request, bootstrap=None):
    """Configure the sole hardware NIC by MAC and optionally install the private bundle."""
    settings = {
        "match": {"macaddress": "MAC_PLACEHOLDER"}, "dhcp4": False, "dhcp6": False,
        "accept-ra": False, "addresses": [request["private_address"]],
        "routes": [{"to": "default", "via": config["AERIS_PRIVATE_GATEWAY"]}],
        "nameservers": {"addresses": [config["AERIS_PRIVATE_DNS"]]},
    }
    netplan = json.dumps({"network": {"version": 2, "ethernets": {"aeris": settings}}})
    script = """set -eu
set -- /sys/class/net/*/device
[ "$#" -eq 1 ] && [ -e "$1" ] || { echo 'Expected one hardware NIC' >&2; exit 1; }
mac=$(cat "$(dirname "$1")/address")
umask 077
printf '%s\\n' 'NETPLAN' | sed "s/MAC_PLACEHOLDER/$mac/" > /etc/netplan/99-aeris.yaml
netplan generate
netplan apply
""".replace("NETPLAN", netplan)
    cloud_init = {"bootcmd": [["sh", "-c", script]]}
    if bootstrap is not None:
        cloud_init["write_files"] = [{
            "path": "/usr/local/sbin/aeris-bootstrap.sh",
            "owner": "root:root",
            "permissions": "0700",
            "content": bootstrap_user_data(config, request, bootstrap),
        }]
        cloud_init["runcmd"] = [["/usr/local/sbin/aeris-bootstrap.sh"]]
    return "#cloud-config\n" + json.dumps(cloud_init) + "\n"


def vm_spec(profile, config, request, bootstrap=None):
    """Attach existing private infrastructure in Katapult's documented XML spec."""
    validate_request(request)
    root = ET.Element("VirtualMachineSpec")
    ET.SubElement(root, "DataCenter", by="id").text = config["KATAPULT_DATA_CENTER_ID"]
    ET.SubElement(root, "Name").text = worker_hostname(request["request_id"])
    hostname = ET.SubElement(root, "Hostname")
    ET.SubElement(hostname, "Hostname").text = worker_hostname(request["request_id"])
    ET.SubElement(root, "Description").text = f"Aeris request {request['request_id']}, pool {request['pool_id']}"
    resources = ET.SubElement(root, "Resources")
    ET.SubElement(resources, "Package", by="permalink").text = config["KATAPULT_PACKAGE"]
    template = ET.SubElement(root, "DiskTemplate")
    ET.SubElement(template, "DiskTemplate", by="permalink").text = config["KATAPULT_UBUNTU_TEMPLATE"]
    ET.SubElement(template, "Version", by="number").text = config["KATAPULT_UBUNTU_VERSION"]
    ET.SubElement(ET.SubElement(root, "CloudInit"), "UserData").text = cloud_config(config, request, bootstrap)
    disk = ET.SubElement(ET.SubElement(root, "SystemDisks"), "Disk")
    ET.SubElement(disk, "Name").text = "System Disk"
    ET.SubElement(disk, "Size").text = str(profile["system_disk_gb"])
    interface = ET.SubElement(ET.SubElement(root, "NetworkInterfaces"), "NetworkInterface")
    ET.SubElement(interface, "VirtualNetwork", by="id").text = config["KATAPULT_VIRTUAL_NETWORK_ID"]
    groups = ET.SubElement(root, "SecurityGroups")
    for group in config["security_group_ids"]:
        ET.SubElement(groups, "SecurityGroup", by="id").text = group
    keys = ET.SubElement(ET.SubElement(root, "AuthorizedKeys", continuous_management="no"), "SSHKeys")
    ET.SubElement(keys, "SSHKey", by="id").text = config["KATAPULT_SSH_KEY_ID"]
    ET.indent(root, space="  ")
    return ET.tostring(root, encoding="unicode") + "\n"


def deployment_plan(profile, config, request, bootstrap=None):
    """Render worker-only creation with a visible live-deployment/bootstrap gate."""
    body = {
        "organization": {"id": config["KATAPULT_ORGANIZATION_ID"]},
        "xml": vm_spec(profile, config, request, bootstrap),
        "annotations": [
            {"key": "aeris.request_id", "value": request["request_id"]},
            {"key": "aeris.pool_id", "value": str(request["pool_id"])},
        ],
    }
    return {
        "contract_version": 1, "live_deployment_enabled": False,
        "contains_bootstrap_credential": bootstrap is not None,
        "request": request, "aeris_url": config["AERIS_URL"],
        "worker_api_url": worker_endpoint(request),
        "create": {"method": "POST",
                   "url": API + "/organizations/organization/virtual_machines/build_from_spec",
                   "body": body},
        "poll": {"method": "GET", "url": API + "/virtual_machines/builds/virtual_machine_build",
                 "query": {"virtual_machine_build[id]": "<ID_RETURNED_BY_CREATE>"}},
        "existing_infrastructure": {
            "virtual_network_id": config["KATAPULT_VIRTUAL_NETWORK_ID"],
            "security_group_ids": config["security_group_ids"],
            "management_cidr": config["AERIS_MANAGEMENT_CIDR"],
        },
        "blocked_until": [
            "Operator private egress and static guest configuration for a reserved address are verified.",
            "Confirm cloud-init delivery and static networking on the private-only test VM.",
            "Aeris implements scoped authorization, worker enrollment and event reconciliation.",
        ],
        "ownership": "Only the worker VM is created. Network/security-group definitions are never changed.",
    }


class Preflight:
    def __init__(self, config, token, transport=None):
        """Use authenticated read-only provider operations."""
        self.config = config
        self.token = token
        self.transport = transport if transport is not None else Transport()

    def get(self, path, query):
        """Keep every provider request on the fixed Katapult API origin."""
        return self.transport.request("GET", API + path + "?" + urlencode(query), self.token)

    def organization_resources(self, resource):
        return self.pages("/organizations/organization/" + resource, resource,
                          {"organization[id]": self.config["KATAPULT_ORGANIZATION_ID"]})

    def pages(self, path, resource, query):
        """Bound pagination and refuse incomplete/malformed discovery results."""
        records = []
        for page in range(1, 101):
            result = self.get(path, dict(query, page=page, per_page=100))
            rows = result.get(resource)
            pagination = result.get("pagination")
            if not isinstance(rows, list) or not isinstance(pagination, dict) \
                    or type(pagination.get("current_page")) is not int or pagination["current_page"] != page:
                raise ProvisioningError("Provider returned invalid resource discovery/pagination.")
            per_page = pagination.get("per_page")
            if type(per_page) is not int or not 1 <= per_page <= 100 or len(rows) > per_page:
                raise ProvisioningError("Provider returned invalid discovery page sizes.")
            if any(not isinstance(row, dict) or not isinstance(row.get("id"), str) for row in rows):
                raise ProvisioningError("Provider returned invalid resource records.")
            records.extend(rows)
            total = pagination.get("total_pages")
            if total is not None:
                if type(total) is not int or total < page:
                    raise ProvisioningError("Provider returned invalid page counts.")
                if page == total:
                    return records
            elif len(rows) < per_page:
                return records
        raise ProvisioningError("Provider discovery exceeded its bounded page limit.")

    def verify_machine(self, profile):
        packages = self.pages("/virtual_machine_packages", "virtual_machine_packages",
                              {"organization[id]": self.config["KATAPULT_ORGANIZATION_ID"]})
        package = next((p for p in packages if p.get("permalink") == self.config["KATAPULT_PACKAGE"]), None)
        worker = profile["worker"]
        if not package or any(type(package.get(key)) is not int for key in
                              ("cpu_cores", "memory_in_gb", "storage_in_gb")):
            raise ProvisioningError("Package unavailable or missing resource information.")
        cpu = package["cpu_cores"] * 1000
        memory = package["memory_in_gb"] * 1024
        if worker["site_cpu_millis"] > cpu - max(250, cpu // 10) or \
                worker["site_memory_mb"] > memory - max(256, memory // 10) or \
                package["storage_in_gb"] < profile["system_disk_gb"]:
            raise ProvisioningError("Choose a larger package for the system disk and CPU/RAM overhead.")
        permalink = self.config["KATAPULT_UBUNTU_TEMPLATE"]
        path = "/disk_templates/disk_template"
        template = self.get(path, {"disk_template[permalink]": permalink}).get("disk_template")
        if not isinstance(template, dict) or template.get("permalink") != permalink or \
                not re.search(r"\bUbuntu\s+24\.04\b", str(template.get("name")), re.I):
            raise ProvisioningError("Expected an Ubuntu 24.04 disk template.")
        versions = self.pages(path + "/versions", "disk_template_versions",
                              {"disk_template[id]": identifier(template.get("id"), "template id")})
        if not any(v.get("stable") is True and type(v.get("number")) is int and
                   v["number"] == int(self.config["KATAPULT_UBUNTU_VERSION"]) and
                   type(v.get("size_in_gb")) is int and 0 < v["size_in_gb"] <= profile["system_disk_gb"]
                   for v in versions):
            raise ProvisioningError("Pinned template version unavailable, unstable or too large.")

    def verify(self, profile):
        """Verify existing resources without modifying them or their rules."""
        networks = self.organization_resources("virtual_networks")
        network = next((item for item in networks if item["id"] == self.config["KATAPULT_VIRTUAL_NETWORK_ID"]), None)
        if network is None or not isinstance(network.get("data_center"), dict) \
                or network["data_center"].get("id") != self.config["KATAPULT_DATA_CENTER_ID"]:
            raise ProvisioningError("The private network must belong to this organization and data center.")
        groups = self.organization_resources("security_groups")
        group_ids = {item["id"] for item in groups}
        for group in self.config["security_group_ids"]:
            if group not in group_ids:
                raise ProvisioningError("A selected security group is not available in this organization.")
            result = self.get("/security_groups/security_group", {"security_group[id]": group})
            details = result.get("security_group")
            if not isinstance(details, dict) or details.get("id") != group \
                    or details.get("allow_all_inbound") is not False:
                raise ProvisioningError("Security groups must explicitly disable allow-all inbound.")
        self.verify_machine(profile)
        return {"verified": True, "read_only": True, "network_id": network["id"],
                "security_group_ids": self.config["security_group_ids"],
                "note": "Verify rules, SSH key, guest address, egress and installed OS independently."}


def write_outputs(plan, destination, server_id):
    """Write only non-secret contracts and provider request previews."""
    if plan.get("contains_bootstrap_credential") is True:
        raise ContractError("Secret-bearing deployment plans cannot be written to preview files.")
    destination.mkdir(parents=True, exist_ok=True)
    documents = {
        "request.json": plan["request"], "plan.json": plan,
        "katapult-build-request.json": plan["create"]["body"],
        "bootstrap-manifest.json": {
            "request": plan["request"], "aeris_url": plan["aeris_url"],
            "worker_api_url": plan["worker_api_url"],
            "status": "blocked_pending_bootstrap_and_enrollment",
        },
        "infrastructure-event.json": make_event(plan["request"], "requested", "katapult"),
    }
    if server_id is not None:
        documents["infrastructure-event.json"] = make_event(
            plan["request"], "infrastructure_created", "katapult", server_id)
    for name, value in documents.items():
        (destination / name).write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")
    (destination / "vm-spec.xml").write_text(plan["create"]["body"]["xml"], encoding="utf-8")


def main(argv=None):
    """Keep billable test creation separate from all workflow operations."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("demo", "render", "preflight", "create-test-vm", "resume"))
    parser.add_argument("--confirm-billable-request")
    parser.add_argument("--pool-mode", choices=MODES)
    parser.add_argument("--profile", default=PROFILES[0])
    parser.add_argument("--profile-json")
    parser.add_argument("--request-id")
    parser.add_argument("--pool-id", type=int)
    parser.add_argument("--private-address")
    parser.add_argument("--out", type=Path, default=ROOT / "out")
    args = parser.parse_args(argv)
    try:
        if args.command == "demo":
            args.request_id = args.request_id if args.request_id is not None else "demo-001"
            args.pool_id = args.pool_id if args.pool_id is not None else 1
            args.private_address = args.private_address if args.private_address is not None else "10.42.0.20/24"
        elif any(value is None for value in (args.request_id, args.pool_id, args.private_address)):
            raise ContractError("Supply --request-id, --pool-id and an explicitly reserved --private-address.")
        environment = read_json(ROOT / "examples" / "github-variables.json") if args.command == "demo" else os.environ
        config = configuration(environment)
        identifier(args.profile, "profile")
        if args.profile_json:
            if args.command not in ("render", "preflight") or not args.pool_mode or len(args.profile_json) > 4096:
                raise ContractError("A portal profile is allowed only for a pool-bound preview or preflight.")
            profile = json.loads(args.profile_json)
        else:
            if args.profile not in PROFILES:
                raise ContractError("Unknown repository profile.")
            profile = read_json(ROOT / "profiles" / (args.profile + ".json"))
        request = request_terms(profile, args.profile, config, args.request_id, args.pool_id, args.private_address)
        if args.pool_mode and request["pool_mode"] != args.pool_mode:
            raise ContractError("Profile does not match the Aeris pool mode.")
        if args.command in ("preflight", "create-test-vm", "resume"):
            if any("DEMO_ONLY" in value for value in config.values() if isinstance(value, str)):
                raise ContractError("Demo resource identifiers cannot be used for provider preflight.")
            client = Preflight(config, os.environ.get("KATAPULT_API_TOKEN"))
            if args.command == "preflight":
                result = client.verify(profile)
            else:
                if args.command == "create-test-vm":
                    if os.environ.get("GITHUB_ACTIONS"):
                        raise ContractError("Use a persistent local journal, not a GitHub runner.")
                    if args.confirm_billable_request != args.request_id:
                        raise ContractError("Repeat the request ID with --confirm-billable-request to create a paid VM.")
                    client.verify(profile)
                result = provision(client, deployment_plan(profile, config, request),
                                   Path.home() / ".aeris-katapult" / "requests.sqlite",
                                   create=args.command == "create-test-vm")
        else:
            plan = deployment_plan(profile, config, request)
            write_outputs(plan, args.out, "vm_DEMO_ONLY" if args.command == "demo" else None)
            result = {"preview": True, "cloud_requests_sent": False,
                      "live_deployment_enabled": False, "outputs": str(args.out.resolve())}
    except (ContractError, ProvisioningError, ValueError, TypeError, KeyError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
