# Aeris Katapult Connector

Initial provider connector for Ubuntu 24.04 LTS workers on Krystal's Katapult
Cloud. Paired with the separate [Aeris Provisioning Helper](../aeris-provisioning-helper/README.md).
Both projects are local development scaffolds, not published template repositories
or production releases.

**Implemented:** offline deployment rendering, strict required configuration,
shared provisioning contracts, a GitHub preparation workflow and authenticated,
read-only checks of existing networks/security groups.

**Experimental:** a separate local command can create a **billable** test VM with
static guest networking. Neither the workflow nor Aeris invokes it. No automatic
worker installation, enrollment, readiness or destruction.

## Recommended topology

Operators set up the environment **before** using the connector:

- Aeris and workers share an existing private virtual network, or a routed private
  connection/VPN.
- Existing security groups allow the worker API only from Aeris management
  addresses, and SSH only from approved VPN/bastion sources.
- The private network has tested outbound routing/NAT for Ubuntu packages,
  container images, Katapult services and Cloudflare tunnels.
- Reserve a unique private IP in your own inventory first, excluding gateways,
  DNS and other infrastructure. No DHCP server is assumed.

The planned creation request attaches the supplied private network and security
groups **at VM creation**, using Katapult's documented advanced XML specification.
It has no public-network interface or IP allocation. It never creates/deletes
networks/security groups, changes their rules or replaces shared associations.
Guest firewall configuration and provider rule correctness remain prerequisites,
not claims made by a rendered XML document.

## Local walkthrough

Python 3.9+, with no third-party runtime dependencies:

```sh
cd aeris-katapult-connector
export PYTHONPATH="$PWD/../aeris-provisioning-helper/src"
export PYTHONDONTWRITEBYTECODE=1
python3 -m unittest discover -s tests -v
python3 scripts/connector.py demo
python3 scripts/connector.py demo --profile krystal-ubuntu-dedicated \
  --request-id demo-002 --pool-id 2 --private-address 10.42.0.21/24 \
  --out out/dedicated
```

`demo` explicitly uses fabricated [GitHub Variables](examples/github-variables.json)
and a fabricated server ID. It never contacts Katapult or Aeris. The example
release tags/digest are syntactically valid **illustrations**, not verified releases.

Open the generated files:

- [Plan and visible deployment gates](out/plan.json)
- [Private-network VM XML](out/vm-spec.xml)
- [Katapult build request preview](out/katapult-build-request.json)
- [Common Aeris request](out/request.json)
- [Non-secret bootstrap manifest](out/bootstrap-manifest.json)
- [Fabricated infrastructure-created event](out/infrastructure-event.json)

The same outputs for the second profile live in `out/dedicated/`.

`render` instead requires real operator Variables from the environment and
explicit `--request-id`, `--pool-id`, and `--private-address` terms. It does not
default to the demo address and emits only a `requested` event: no server has
actually been created.

```sh
# First configure every required Variable below in your environment.
python3 scripts/connector.py render --profile krystal-ubuntu-shared \
  --request-id order-001 --pool-id 7 --private-address 10.42.0.30/24
python3 -m aeris_provisioning_helper validate --request out/request.json
python3 -m aeris_provisioning_helper report --event out/infrastructure-event.json
```

The final command is a **preview**, printing `"sent": false` without contacting
Aeris. Do not send fabricated demo events to a real portal.

## Versions

Each major version has a long-lived branch, such as `1.x`. Fixes and compatible
changes land there, and release tags such as `v1.0.0` mark exact versions.

In Aeris, set the connector's **Branch or tag** to the version branch to receive
compatible fixes (for example `1.x`), or to a release tag to pin an exact version.
Use the matching helper version for `AERIS_HELPER_REF`. Limit the GitHub
environment's deployment branches and tags to the refs you use.

## GitHub configuration

After the connector and helper are published, create a private copy of the
connector template and create a GitHub Environment containing these **Variables**:

| Variable | Value |
| --- | --- |
| `AERIS_URL` | Your Aeris HTTPS origin, no path/query or credentials |
| `KATAPULT_ORGANIZATION_ID` | Existing organization ID |
| `KATAPULT_DATA_CENTER_ID` | Data center containing the private network |
| `KATAPULT_VIRTUAL_NETWORK_ID` | Existing private virtual-network ID |
| `KATAPULT_SECURITY_GROUP_IDS` | JSON array of existing group IDs, e.g. `["sg_example"]` |
| `KATAPULT_UBUNTU_TEMPLATE` | Operator-approved Ubuntu 24.04 template permalink |
| `KATAPULT_UBUNTU_VERSION` | Stable version number from the template's versions list, not its ID |
| `KATAPULT_SSH_KEY_ID` | Existing organization SSH key ID for test access, not key material |
| `AERIS_PRIVATE_GATEWAY` | Usable router IP on the worker subnet |
| `AERIS_PRIVATE_DNS` | Reachable private IPv4 resolver |
| `KATAPULT_PACKAGE` | VM package permalink, sized for the worker and host overhead |
| `AERIS_PRIVATE_SUBNET` | Canonical RFC1918 IPv4 guest subnet, e.g. `10.42.0.0/24` |
| `AERIS_MANAGEMENT_CIDR` | Private source CIDR permitted to manage worker APIs |
| `AERIS_PROTECTED_SUBNETS` | JSON array of every non-public routed IPv4 subnet, including the worker and management networks |
| `AERIS_SITE_ID_START` / `AERIS_SITE_ID_END` | Dedicated inclusive host UID/GID range for worker environments; 100000 or higher, at most 65536 IDs. Use `1000000`/`1065535`: it avoids Ubuntu's default `/etc/subuid` ranges, which start at 100000 |
| `AERIS_WORKER_VERSION` | Approved explicit worker release tag |
| `AERIS_RUNTIME_VERSION` | Approved explicit runtime release tag |
| `AERIS_RUNTIME_REFERENCE` | Approved immutable Aeris runtime reference with SHA256 digest |
| `AERIS_HELPER_REPOSITORY` | Published shared helper `owner/repository` |
| `AERIS_HELPER_REF` | Helper version branch (e.g. `1.x`), release tag (e.g. `v1.0.0`) or full commit SHA |

To connect the copy to Aeris, install the operator's Aeris GitHub App on the
repository (Actions: read and write), then add it under **Settings > Integrations
> GitHub > Provisioning connectors** in Aeris and choose **Check access**. The
repository can stay private: Aeris requests a token scoped to that one repository
on each dispatch.

The workflow requires the helper repository/ref explicitly: it does not assume
the currently local helper has already been published. The recommended helper
repository is public. For a private (customised) helper, add the **Secret**
`AERIS_HELPER_TOKEN`: a fine-grained token or GitHub App installation token with
read-only `contents` access to that helper repository only. Use the helper's
version branch matching this connector (e.g. `1.x`) to receive compatible fixes,
or a release tag or commit SHA to pin an exact version. Each run records the
helper commit it used in the job summary.

[Tests](.github/workflows/tests.yml) run on every push and pull request against the
same helper Variables, falling back to the public helper's `1.x` branch when unset.

For the optional provider preflight, configure the **Secret**
`KATAPULT_API_TOKEN`. Use an organization-scoped token with
`virtual_networks:read`, `security_groups:read`, `virtual_machine_packages:read`
and `disk_templates:read`. A source-restricted token needs
a runner whose egress addresses satisfy that restriction.

GitHub templates cannot create empty Secrets or copy values. These names are
documented requirements; operators add values themselves. Never put long-lived
credentials in profiles, workflow inputs, generated files, user-data or logs. A
future live first boot may contain only the short-lived, single-use Aeris bundle
credential in private cloud-init user-data; it is not included in preview files.

[The workflow](.github/workflows/provision-worker.yml) tests both projects,
renders a selected profile, validates its request through the helper action,
optionally performs **GET-only** provider checks, and saves only a short-lived
allowlist of non-secret preview files. It never sends a VM creation request.
Protect the chosen GitHub Environment and review connector/helper updates before
making provider credentials available to them.

For future live reporting, the helper can obtain a request-scoped GitHub OIDC
identity; the portal currently authenticates that identity but does not support
the helper's alternative scoped token. Enrollment is not implemented and live
reporting remains gated. A GitHub runner must be able to reach the Aeris origin
if reporting is enabled. Do not expose worker management publicly to make a
hosted runner work.

## Profiles and placement

[Shared](profiles/krystal-ubuntu-shared.json) and
[site-dedicated](profiles/krystal-ubuntu-dedicated.json), plus
[organization-dedicated](profiles/krystal-ubuntu-organization.json) profiles specify
system disk size, API port and site resource budgets. The workflow checks the
selected profile against the pool mode supplied by Aeris.

Infrastructure IDs and release identities for preview and preflight belong in
Variables rather than placeholder fields in connector profiles. Aeris provisioning
profiles can separately record release selections for future live runs; this
connector does not yet install from those selections. Verify CPU/RAM, disk
headroom, template OS and release compatibility yourself; rendering does not prove their availability or
create isolation. Aeris pool policies determine actual placement.

An updated Aeris portal can also dispatch a non-secret profile snapshot and its
provider package permalink. The workflow accepts that snapshot only for preview
and read-only preflight and checks its pool mode and contract. Publish and pin
the updated connector before dispatching portal profiles. It does not create,
install or enroll a worker; never put credentials in the snapshot.

## Read-only provider preflight

With real Variables and the provider Secret available:

```sh
python3 scripts/connector.py preflight --request-id order-001 --pool-id 7 \
  --private-address 10.42.0.30/24
```

This checks that the private network belongs to the configured organization/data
center, selected security groups belong to that organization, and each explicitly
disables allow-all inbound. Discovery is bounded and paginated. Demo resource
identifiers are rejected before provider access.

It checks package CPU/RAM against the worker's minimum host-overhead formula,
and checks storage, template name and stable version size. The installed worker
must still verify actual host capacity, which can differ from package information.
Preflight does **not** verify the installed OS, SSH key ownership, individual
firewall rules, IP availability, connectivity or egress.

## Local billable test only

After successful preflight, check console access and pricing. Use a separate
local token with the read scopes above plus `virtual_machines`. Never put a
write-capable token in the preparation workflow. Use one persistent workstation,
one operator-managed reservation and a fresh unique ID. Inspect `render` first.

```sh
# Example only: substitute your reservation and ID. This incurs charges.
python3 scripts/connector.py create-test-vm --request-id lab-001 --pool-id 7 \
  --private-address 10.42.0.30/24 --confirm-billable-request lab-001
# Poll again without creating anything:
python3 scripts/connector.py resume --request-id lab-001 --pool-id 7 \
  --private-address 10.42.0.30/24
```

The SQLite journal at `~/.aeris-katapult/requests.sqlite` records the request
before the POST, then task/build IDs and observed VM identity. Polling stops after
roughly ten minutes. Keep the same inputs and journal for resume. Lost responses
without a build ID require manual reconciliation by request annotation. The
journal retains reservations even on failure; it is not cross-host IPAM.

The [Krystal SDK](https://github.com/krystal/go-katapult/blob/main/buildspec/virtual_machine_spec.go)
supports `CloudInit/UserData` in the XML build. The boot command matches a single
hardware NIC by MAC and applies Netplan. Test whether the image receives user data
without initial network connectivity. Check the console, `cloud-init status --long`,
`ip -br address`, `ip route`, DNS resolution and outbound HTTPS. In Katapult
confirm the private NIC, no public IP and expected groups. Confirm approved SSH
access from the management network. If delivery fails, retain console diagnostics;
do not add a public NIC. Manually remove the test VM when finished to stop charges.

The helper has a request-scoped bootstrap client and the connector can render
private cloud-init that polls Aeris and invokes the bundled `install.sh
--unattended` with explicit Linux isolation settings. The current workflow does
not request a bootstrap credential, create a VM, or put a credential in an
artifact; live dispatch remains disabled. Do not turn it on until the full
create/install/enrollment/readiness path has been tested. Enrollment and
independent Aeris readiness still require portal work.

Persist and reconcile uncertain outcomes before retrying creation. Annotation
values are correlation metadata, not provider idempotency guarantees. Never
automatically destroy a worker that might contain customer data.

## Official references

- [Katapult developer hub](https://docs.katapult.io/docs/dev/welcome)
- [XML VM specifications](https://docs.katapult.io/docs/dev/key-concepts/virtual-machine-specs)
- [Advanced VM build](https://docs.katapult.io/docs/api/core/post-organization-virtual-machines-build-from-spec)
- [Build polling](https://docs.katapult.io/docs/api/core/get-virtual-machines-builds-virtual-machine-build)
- [Organization virtual networks](https://docs.katapult.io/docs/api/core/get-organization-virtual-networks)
- [Organization security groups](https://docs.katapult.io/docs/api/core/get-organization-security-groups)
