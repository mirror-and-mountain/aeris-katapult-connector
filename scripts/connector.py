#!/usr/bin/env python3
"""Prepare private Katapult workers or explicitly create one infrastructure-only test VM."""

import argparse
import ipaddress
import json
import os
import re
import shlex
import sys
import time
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
DEFAULT_GVISOR_RELEASE = "20251208.0"
PROVISION_BUILD_TIMEOUT_SECONDS = 2100
PROVISION_POLL_INTERVAL_SECONDS = 10
PROFILES = ("krystal-ubuntu-shared", "krystal-ubuntu-dedicated", "krystal-ubuntu-organization")
REQUIRED_VARIABLES = (
    "AERIS_URL", "KATAPULT_ORGANIZATION_ID", "KATAPULT_DATA_CENTER_ID",
    "KATAPULT_VIRTUAL_NETWORK_ID", "KATAPULT_SECURITY_GROUP_IDS",
    "KATAPULT_UBUNTU_TEMPLATE", "KATAPULT_PACKAGE", "AERIS_PRIVATE_SUBNET",
    "KATAPULT_UBUNTU_VERSION", "KATAPULT_SSH_KEY_ID",
    "AERIS_PRIVATE_GATEWAY", "AERIS_PRIVATE_DNS",
    "AERIS_MANAGEMENT_CIDR", "AERIS_PROTECTED_SUBNETS",
    "AERIS_SITE_ID_START", "AERIS_SITE_ID_END",
)
FALLBACK_RELEASE_VARIABLES = (
    "AERIS_WORKER_VERSION", "AERIS_RUNTIME_VERSION", "AERIS_RUNTIME_REFERENCE",
)
SSH_DEFAULTS = {
    "SUDO_USER": "kc-user", "ALLOW_ROOT_SSH_LOGIN": "false",
    "ALLOW_PASSWORD_AUTH": "false", "SSH_PORT": "22",
}


def read_json(path):
    """Read local configuration."""
    return json.loads(path.read_text(encoding="utf-8"))


def configuration(environment):
    """Load required GitHub Variables, never provider credentials."""
    missing = [name for name in REQUIRED_VARIABLES if not environment.get(name)]
    if missing:
        raise ContractError("Missing GitHub Variables: " + ", ".join(missing))
    values = {name: environment[name] for name in REQUIRED_VARIABLES}
    values.update({name: environment.get(name, "") for name in FALLBACK_RELEASE_VARIABLES})
    values["AERIS_ALLOW_PROVISIONING"] = environment.get("AERIS_ALLOW_PROVISIONING", "false")
    values["AERIS_GVISOR_RELEASE"] = environment.get("AERIS_GVISOR_RELEASE", DEFAULT_GVISOR_RELEASE)
    values.update({name: default if environment.get(name, "") == "" else environment[name]
                   for name, default in SSH_DEFAULTS.items()})
    for name, value in values.items():
        if not isinstance(value, str) or value != value.strip() or any(ord(char) < 32 for char in value):
            raise ContractError(f"{name} must be a string without surrounding whitespace/control characters.")
    https_url(values["AERIS_URL"], base=True)
    if not re.fullmatch(r"[a-z_][a-z0-9_-]{0,31}", values["SUDO_USER"]) or values["SUDO_USER"] == "root":
        raise ContractError("SUDO_USER must be a non-root Linux username of at most 32 lowercase letters, digits, hyphens or underscores.")
    for name in ("ALLOW_ROOT_SSH_LOGIN", "ALLOW_PASSWORD_AUTH"):
        if values[name] not in ("true", "false"):
            raise ContractError(f"{name} must be exactly true or false.")
    if not re.fullmatch(r"[1-9][0-9]{0,4}", values["SSH_PORT"]) or int(values["SSH_PORT"]) > 65535:
        raise ContractError("SSH_PORT must be an integer between 1 and 65535.")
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
    if values["AERIS_ALLOW_PROVISIONING"] not in ("true", "false"):
        raise ContractError("AERIS_ALLOW_PROVISIONING must be exactly true or false.")
    if not re.fullmatch(r"[0-9]{8}\.[0-9]+", values["AERIS_GVISOR_RELEASE"]):
        raise ContractError("AERIS_GVISOR_RELEASE must be a pinned release such as 20251208.0.")
    return values


def request_terms(profile, name, config, request_id, pool_id, address):
    """Bind portal release snapshots or repository defaults to a common request."""
    required = {"schema_version", "pool_mode", "system_disk_gb", "worker"}
    if not isinstance(profile, dict) or set(profile) not in (required, required | {"releases"}) \
            or type(profile["schema_version"]) is not int or profile["schema_version"] != 1:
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
    releases = profile.get("releases")
    if releases is not None:
        if not isinstance(releases, dict) or set(releases) != {
            "worker_version", "runtime_version", "runtime_reference"
        }:
            raise ContractError("The portal release snapshot has unsupported fields.")
        worker = dict(worker, version=releases["worker_version"],
                      runtime_version=releases["runtime_version"],
                      runtime_reference=releases["runtime_reference"])
    else:
        if any(not config[name] for name in FALLBACK_RELEASE_VARIABLES):
            raise ContractError("Provide the pinned Aeris releases in the portal profile or configure all three release fallback variables.")
        worker = dict(worker, version=config["AERIS_WORKER_VERSION"],
                      runtime_version=config["AERIS_RUNTIME_VERSION"],
                      runtime_reference=config["AERIS_RUNTIME_REFERENCE"])
    if type(worker["site_disk_mb"]) is not int or worker["site_disk_mb"] >= profile["system_disk_gb"] * 1000:
        raise ContractError("Site disk allowance must leave space on the system disk for the host.")
    if worker["api_port"] == int(config["SSH_PORT"]):
        raise ContractError("SSH_PORT must differ from the worker API port.")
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
export HOME=/root
umask 077
# Ubuntu mounts /run noexec; the bundle installer must run from this directory.
work=$(mktemp -d /var/lib/aeris-bootstrap.XXXXXX)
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
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \\
    ca-certificates curl docker.io docker-compose-v2 nftables python3 tar git golang-go
systemctl enable --now docker
case "$(dpkg --print-architecture)" in
    amd64) gvisor_arch=x86_64 ;;
    *) echo "The current worker bundle and gVisor release require amd64." >&2; exit 1 ;;
esac
gvisor_url=https://storage.googleapis.com/gvisor/releases/release/{shlex.quote(config["AERIS_GVISOR_RELEASE"])}/"$gvisor_arch"/runsc
curl -fsSL "$gvisor_url" -o "$work/runsc"
curl -fsSL "$gvisor_url.sha512" -o "$work/runsc.sha512"
(cd "$work" && sha512sum --check runsc.sha512)
install -m 0755 "$work/runsc" /usr/local/bin/runsc
runsc install
systemctl restart docker
set -- /sys/class/net/*/device
[ "$#" -eq 1 ] && [ -e "$1" ] || {{ echo "Expected one hardware network uplink." >&2; exit 1; }}
uplink=$(basename "$(dirname "$1")")
cd "$work"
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


def ssh_access_script(config):
    """Copy the provider-installed key once, then validate and activate the requested SSH policy."""
    user = config["SUDO_USER"]
    root_login = "yes" if config["ALLOW_ROOT_SSH_LOGIN"] == "true" else "no"
    password_auth = "yes" if config["ALLOW_PASSWORD_AUTH"] == "true" else "no"
    port = config["SSH_PORT"]
    return f"""#!/bin/sh
set -eu
user={shlex.quote(user)}
home={shlex.quote('/home/' + user)}
[ "$(id -u "$user")" -ge 1000 ] && [ "$(getent passwd "$user" | cut -d: -f6)" = "$home" ] || {{
    echo "Expected a non-system sudo user with its own home directory." >&2; exit 1;
}}
[ -s /root/.ssh/authorized_keys ] && [ ! -L /root/.ssh/authorized_keys ] || {{
    echo "Katapult did not install the selected SSH key; refusing worker installation." >&2; exit 1;
}}
[ ! -L "$home" ] && [ ! -L "$home/.ssh" ] && [ ! -L "$home/.ssh/authorized_keys" ] || {{
    echo "Refusing symlinked admin SSH paths." >&2; exit 1;
}}
install -d -m 0700 -o "$user" -g "$(id -gn "$user")" "$home/.ssh"
install -m 0600 -o "$user" -g "$(id -gn "$user")" /root/.ssh/authorized_keys "$home/.ssh/authorized_keys"
visudo -c
install -d -m 0755 /run/sshd
/usr/sbin/sshd -t
effective=$(/usr/sbin/sshd -T)
for expected in 'port {port}' 'permitrootlogin {root_login}' 'passwordauthentication {password_auth}' 'kbdinteractiveauthentication no'; do
    printf '%s\\n' "$effective" | grep -Fx "$expected" >/dev/null || {{
        echo "Effective SSH policy does not match the requested settings." >&2; exit 1;
    }}
done
[ "$(printf '%s\\n' "$effective" | grep -c '^port ')" -eq 1 ] || {{
    echo "Unexpected additional SSH listening ports." >&2; exit 1;
}}
systemctl daemon-reload
if systemctl is-active --quiet ssh.socket; then
    systemctl restart ssh.socket ssh.service
else
    systemctl restart ssh.service
fi
"""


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
    root_login = "yes" if config["ALLOW_ROOT_SSH_LOGIN"] == "true" else "no"
    password_auth = "yes" if config["ALLOW_PASSWORD_AUTH"] == "true" else "no"
    cloud_init = {
        "bootcmd": [["sh", "-c", script]],
        # Preserve Katapult's unmodified root keys for the one-time admin copy.
        # Root login is controlled by sshd, not cloud-init's forced-command key wrapper.
        "disable_root": False,
        "ssh_pwauth": config["ALLOW_PASSWORD_AUTH"] == "true",
        "users": [{
            "name": config["SUDO_USER"], "homedir": "/home/" + config["SUDO_USER"],
            "shell": "/bin/bash", "groups": ["sudo"], "sudo": ["ALL=(ALL) NOPASSWD:ALL"],
            "lock_passwd": True,
        }],
        "write_files": [{
            "path": "/etc/ssh/sshd_config.d/00-aeris-access.conf",
            "owner": "root:root", "permissions": "0600",
            "content": f"Port {config['SSH_PORT']}\nPermitRootLogin {root_login}\n"
                       f"PasswordAuthentication {password_auth}\nKbdInteractiveAuthentication no\n",
        }, {
            "path": "/usr/local/sbin/aeris-ssh-access.sh",
            "owner": "root:root", "permissions": "0700",
            "content": ssh_access_script(config),
        }],
        "runcmd": [["/usr/local/sbin/aeris-ssh-access.sh"]],
    }
    if bootstrap is not None:
        cloud_init["write_files"].append({
            "path": "/usr/local/sbin/aeris-bootstrap.sh",
            "owner": "root:root",
            "permissions": "0700",
            "content": bootstrap_user_data(config, request, bootstrap),
        })
        cloud_init["runcmd"] = [["sh", "-c",
                                "/usr/local/sbin/aeris-ssh-access.sh && /usr/local/sbin/aeris-bootstrap.sh"]]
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
    """Render worker-only creation and expose live readiness only with a bootstrap credential."""
    body = {
        "organization": {"id": config["KATAPULT_ORGANIZATION_ID"]},
        "xml": vm_spec(profile, config, request, bootstrap),
        "annotations": [
            {"key": "aeris.request_id", "value": request["request_id"]},
            {"key": "aeris.pool_id", "value": str(request["pool_id"])},
        ],
    }
    return {
        "contract_version": 1, "live_deployment_enabled": bootstrap is not None,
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
        "requirements": [
            "The connector environment allows provisioning and has a Katapult API token with the required read and create scopes.",
            "Aeris supports run-scoped installation policies, private worker bundles and replay-safe provisioning events.",
            "The reserved private address, network routing, security groups and outbound package access are operator-verified.",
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
                empty_collection = page == 1 and not rows and total == 0
                if type(total) is not int or (total < page and not empty_collection):
                    raise ProvisioningError(f"Provider returned invalid page counts for {resource} (page {page}).")
                if page == total or empty_collection:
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

    def find_existing_vm(self, request):
        """Find a VM tagged with this exact Aeris request for safe rerun reconciliation."""
        rows = self.pages("/organizations/organization/virtual_machines", "virtual_machines", {
            "organization[id]": self.config["KATAPULT_ORGANIZATION_ID"],
            "annotations[][key]": "aeris.request_id",
            "annotations[][value]": request["request_id"],
        })
        if len(rows) > 1:
            raise ProvisioningError("Multiple Katapult servers carry this Aeris request ID; reconcile them manually.")
        if not rows:
            return None
        vm = rows[0]
        if vm.get("hostname") != worker_hostname(request["request_id"]):
            raise ProvisioningError("The Katapult request annotation belongs to an unexpected server hostname.")
        identifier(vm.get("id"), "VM id")
        return vm

    def ensure_vm_address_available(self, request):
        """Reject an already-used private address or deterministic worker hostname."""
        rows = self.pages("/organizations/organization/virtual_machines", "virtual_machines", {
            "organization[id]": self.config["KATAPULT_ORGANIZATION_ID"],
        })
        reserved = private_address(request["private_address"]).ip
        hostname = worker_hostname(request["request_id"])
        for vm in rows:
            if vm.get("hostname") == hostname:
                raise ProvisioningError("A Katapult server already uses this worker hostname.")
            addresses = vm.get("ip_addresses")
            if not isinstance(addresses, list):
                raise ProvisioningError("Katapult returned an invalid virtual-machine address list.")
            for entry in addresses:
                value = entry.get("address") if isinstance(entry, dict) else None
                if not isinstance(value, str):
                    raise ProvisioningError("Katapult returned an invalid virtual-machine address.")
                try:
                    actual = ipaddress.ip_interface(value).ip if "/" in value else ipaddress.ip_address(value)
                except ValueError:
                    raise ProvisioningError("Katapult returned an invalid virtual-machine address.") from None
                if actual == reserved:
                    raise ProvisioningError("The reserved private address is already assigned to a Katapult server.")


def report_event(aeris, event):
    """Confirm a report after an ambiguous acknowledgement without resubmitting mutations."""
    try:
        return aeris.report(event)
    except ProvisioningError:
        return aeris.inspect(event)


def event_for(aeris, request, phase):
    """Read one replay-stable phase from Aeris, if it has already been recorded."""
    if phase in ("infrastructure_created", "installation_started", "installation_reported"):
        candidate = make_event(request, phase, "katapult", "lookup")
    elif phase in ("failed", "uncertain"):
        candidate = make_event(request, phase, "katapult", error_code="lookup")
    else:
        candidate = make_event(request, phase, "katapult")
    return aeris.event(candidate["event_id"])


def provision_worker(profile, config, request, provider, aeris, *,
                     timeout=PROVISION_BUILD_TIMEOUT_SECONDS, interval=PROVISION_POLL_INTERVAL_SECONDS,
                     sleep=time.sleep):
    """Create one annotated Katapult worker and reconcile every ambiguous boundary without retrying."""
    if config["AERIS_ALLOW_PROVISIONING"] != "true":
        raise ContractError("Set the connector environment variable AERIS_ALLOW_PROVISIONING=true to enable server creation.")
    if type(timeout) is not int or timeout < 1 or type(interval) is not int or interval < 1:
        raise ContractError("Provisioning poll timeout and interval must be positive integers.")

    created = event_for(aeris, request, "infrastructure_created")
    if created is not None:
        return {"request_id": request["request_id"], "provider_server_id": created["provider_server_id"],
                "provider_build_id": created.get("provider_build_id"), "reconciled": True}
    failed = event_for(aeris, request, "failed")
    if failed is not None:
        raise ProvisioningError("This provisioning request was already marked failed; inspect it before starting another.")
    uncertain = event_for(aeris, request, "uncertain")
    if uncertain is not None:
        raise ProvisioningError("This provisioning request has an uncertain outcome; inspect Katapult before retrying.")

    requested_event = make_event(request, "requested", "katapult")
    previous_request = aeris.event(requested_event["event_id"])
    if previous_request is not None:
        existing = provider.find_existing_vm(request)
        if existing is not None:
            event = make_event(request, "infrastructure_created", "katapult", existing["id"])
            report_event(aeris, event)
            return {"request_id": request["request_id"], "provider_server_id": existing["id"],
                    "reconciled": True}
        event = make_event(request, "uncertain", "katapult", error_code="create_outcome_unknown")
        report_event(aeris, event)
        raise ProvisioningError("A previous attempt reached the server-creation boundary; inspect Katapult before retrying.")

    try:
        provider.verify(profile)
        aeris.installation_policy(request)
        existing = provider.find_existing_vm(request)
        if existing is not None:
            report_event(aeris, requested_event)
            event = make_event(request, "infrastructure_created", "katapult", existing["id"])
            report_event(aeris, event)
            return {"request_id": request["request_id"], "provider_server_id": existing["id"],
                    "reconciled": True}
        provider.ensure_vm_address_available(request)
    except (ContractError, ProvisioningError):
        report_event(aeris, make_event(request, "failed", "katapult", error_code="preflight_failed"))
        raise

    report_event(aeris, requested_event)
    try:
        credential = aeris.bootstrap_token(request)
    except (ContractError, ProvisioningError):
        report_event(aeris, make_event(request, "failed", "katapult", error_code="bootstrap_unavailable"))
        raise

    plan = deployment_plan(profile, config, request, credential)
    try:
        created_response = provider.transport.request(
            "POST", plan["create"]["url"], provider.token, plan["create"]["body"],
        )
    except (ContractError, ProvisioningError) as error:
        status_code = getattr(error, "status_code", None)
        if status_code is not None and 400 <= status_code < 500:
            report_event(aeris, make_event(request, "failed", "katapult", error_code="create_rejected"))
        else:
            report_event(aeris, make_event(request, "uncertain", "katapult", error_code="create_unconfirmed"))
        raise

    build = created_response.get("virtual_machine_build")
    task = created_response.get("task")
    try:
        if not isinstance(build, dict) or not isinstance(task, dict):
            raise ContractError("Katapult returned an incomplete VM build acknowledgement.")
        build_id = identifier(build.get("id"), "build id")
        task_id = identifier(task.get("id"), "task id")
        state = build.get("state")
        if state not in ("pending", "building", "draft", "complete", "failed"):
            raise ContractError("Katapult returned an unsupported VM build state.")
    except ContractError:
        report_event(aeris, make_event(request, "uncertain", "katapult", error_code="create_response_invalid"))
        raise ProvisioningError("Katapult's server-creation response could not be reconciled.") from None

    if state == "failed":
        report_event(aeris, make_event(request, "failed", "katapult", build_id=build_id,
                                       error_code="build_failed"))
        raise ProvisioningError("Katapult reported that the server build failed; inspect the provider.")

    deadline = time.monotonic() + timeout
    while True:
        try:
            result = provider.get("/virtual_machines/builds/virtual_machine_build",
                                  {"virtual_machine_build[id]": build_id})
            build = result.get("virtual_machine_build")
            if not isinstance(build, dict) or build.get("id") != build_id:
                raise ProvisioningError("Katapult returned a missing or mismatched VM build.")
            state = build.get("state")
            if state not in ("pending", "building", "draft", "complete", "failed"):
                raise ProvisioningError("Katapult returned an unsupported VM build state.")
        except (ContractError, ProvisioningError):
            report_event(aeris, make_event(request, "uncertain", "katapult", build_id=build_id,
                                           error_code="build_status_unknown"))
            raise

        if state == "failed":
            report_event(aeris, make_event(request, "failed", "katapult", build_id=build_id,
                                           error_code="build_failed"))
            raise ProvisioningError("Katapult reported that the server build failed; inspect the provider.")
        if state == "complete":
            vm = build.get("virtual_machine")
            try:
                if not isinstance(vm, dict) or vm.get("hostname") != worker_hostname(request["request_id"]):
                    raise ContractError("Completed build has an unexpected server identity.")
                server_id = identifier(vm.get("id"), "VM id")
            except ContractError:
                report_event(aeris, make_event(request, "uncertain", "katapult", build_id=build_id,
                                               error_code="build_identity_unknown"))
                raise ProvisioningError("Katapult completed a build without the expected server identity.") from None
            event = make_event(request, "infrastructure_created", "katapult", server_id, build_id)
            report_event(aeris, event)
            return {"request_id": request["request_id"], "task_id": task_id, "provider_build_id": build_id,
                    "provider_server_id": server_id, "build": state, "reconciled": False}
        if time.monotonic() >= deadline:
            report_event(aeris, make_event(request, "uncertain", "katapult", build_id=build_id,
                                           error_code="build_timeout"))
            raise ProvisioningError("Katapult build timed out; inspect the provider before retrying.")
        sleep(min(interval, max(0, deadline - time.monotonic())))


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
    """Keep live workflow provisioning gated and distinct from local billable test commands."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("demo", "render", "preflight", "provision", "create-test-vm", "resume"))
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
            if args.command not in ("render", "preflight", "provision") or not args.pool_mode or len(args.profile_json) > 4096:
                raise ContractError("A portal profile is allowed only for a pool-bound preview, preflight or provision.")
            profile = json.loads(args.profile_json)
        else:
            if args.profile not in PROFILES:
                raise ContractError("Unknown repository profile.")
            profile = read_json(ROOT / "profiles" / (args.profile + ".json"))
        request = request_terms(profile, args.profile, config, args.request_id, args.pool_id, args.private_address)
        if args.pool_mode and request["pool_mode"] != args.pool_mode:
            raise ContractError("Profile does not match the Aeris pool mode.")
        if args.command in ("preflight", "provision", "create-test-vm", "resume"):
            if any("DEMO_ONLY" in value for value in config.values() if isinstance(value, str)):
                raise ContractError("Demo resource identifiers cannot be used for provider preflight.")
            provider = Preflight(config, os.environ.get("KATAPULT_API_TOKEN"))
            if args.command == "preflight":
                result = provider.verify(profile)
            elif args.command == "provision":
                if os.environ.get("GITHUB_ACTIONS") != "true":
                    raise ContractError("Live provisioning is available only in the reviewed GitHub Actions workflow.")
                if config["AERIS_ALLOW_PROVISIONING"] != "true":
                    raise ContractError("Set AERIS_ALLOW_PROVISIONING=true in the connector environment to enable server creation.")
                identity = github_oidc_token(request["request_id"], os.environ)
                aeris = AerisClient(config["AERIS_URL"], identity)
                result = provision_worker(profile, config, request, provider, aeris)
            else:
                if args.command == "create-test-vm":
                    if os.environ.get("GITHUB_ACTIONS"):
                        raise ContractError("Use a persistent local journal, not a GitHub runner.")
                    if args.confirm_billable_request != args.request_id:
                        raise ContractError("Repeat the request ID with --confirm-billable-request to create a paid VM.")
                    provider.verify(profile)
                result = provision(provider, deployment_plan(profile, config, request),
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
