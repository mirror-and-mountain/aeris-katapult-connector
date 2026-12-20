"""Local-only, single-submission test builds. Never run on ephemeral runners."""

import hashlib
import json
import sqlite3
import time
from contextlib import closing

from aeris_provisioning_helper.contracts import identifier, private_address, worker_hostname
from aeris_provisioning_helper.http import ProvisioningError


def provision(client, plan, database, *, create):
    request = plan["request"]
    request_id = request["request_id"]
    address = str(private_address(request["private_address"]).ip)
    network = plan["existing_infrastructure"]["virtual_network_id"]
    fingerprint = hashlib.sha256(json.dumps(plan, sort_keys=True).encode()).hexdigest()
    database.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with closing(sqlite3.connect(database)) as db:
            db.row_factory = sqlite3.Row
            db.execute("""CREATE TABLE IF NOT EXISTS builds (
                request_id TEXT PRIMARY KEY, fingerprint TEXT, network TEXT, address TEXT,
                build_id TEXT, task_id TEXT, vm_id TEXT, state TEXT, UNIQUE(network, address))""")
            with db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT * FROM builds WHERE request_id=?", (request_id,)).fetchone()
                if not row:
                    if not create:
                        raise ProvisioningError("No local record to resume. Check the original state directory.")
                    db.execute("INSERT INTO builds(request_id,fingerprint,network,address,state) VALUES(?,?,?,?,'uncertain')",
                               (request_id, fingerprint, network, address))
                elif row["fingerprint"] != fingerprint:
                    raise ProvisioningError("Request already exists with different deployment terms.")
                elif not row["build_id"]:
                    raise ProvisioningError("Unknown create outcome. Inspect Katapult by request annotation; never resubmit.")
            # Commit the reservation before the only billable operation, including on process interruption.
            if not row:
                response = client.transport.request("POST", plan["create"]["url"], client.token, plan["create"]["body"])
                build = response.get("virtual_machine_build")
                task = response.get("task")
                if not isinstance(build, dict) or not isinstance(task, dict):
                    raise ProvisioningError("Unknown create outcome. Reconcile the request in Katapult.")
                build_id = identifier(build.get("id"), "build id")
                task_id = identifier(task.get("id"), "task id")
                with db:
                    db.execute("UPDATE builds SET build_id=?,task_id=?,state='pending' WHERE request_id=?",
                               (build_id, task_id, request_id))
            else:
                build_id, task_id = row["build_id"], row["task_id"]
            deadline = time.monotonic() + 600
            while time.monotonic() < deadline:
                result = client.get("/virtual_machines/builds/virtual_machine_build",
                                    {"virtual_machine_build[id]": build_id})
                build = result.get("virtual_machine_build")
                if not isinstance(build, dict) or build.get("id") != build_id:
                    raise ProvisioningError("Missing or mismatched Katapult build.")
                state = build.get("state")
                if state not in ("pending", "building", "draft", "complete", "failed"):
                    raise ProvisioningError("Unexpected Katapult build state.")
                vm = build.get("virtual_machine")
                vm_id = identifier(vm.get("id"), "VM id") if isinstance(vm, dict) else None
                with db:
                    db.execute("UPDATE builds SET state=?,vm_id=COALESCE(?,vm_id) WHERE request_id=?",
                               (state, vm_id, request_id))
                if state == "failed":
                    raise ProvisioningError(f"Build {build_id} failed. Inspect Katapult; no resources were deleted.")
                if state == "complete":
                    if not vm_id or vm.get("hostname") != worker_hostname(request_id):
                        raise ProvisioningError("Completed build lacks the expected VM identity.")
                    return {"request_id": request_id, "task_id": task_id, "build_id": build_id, "vm_id": vm_id,
                            "build": state, "reserved_address": request["private_address"],
                            "guest_network_verified": False, "worker_installed": False}
                time.sleep(5)
            raise ProvisioningError(f"Build {build_id} timed out. Use resume with the same terms.")
    except sqlite3.IntegrityError:
        raise ProvisioningError("This private address is already reserved on the selected network.") from None
    except sqlite3.Error:
        raise ProvisioningError("Local journal unavailable. Reconcile with Katapult before retrying.") from None
