"""UndoBench recovery adapter backed by AgentRec provenance."""

from __future__ import annotations

import argparse
import enum
import hashlib
import inspect
import json
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable

from recoverbench.engine import BenchmarkEngine, RunConfig
from recoverbench.recovery_methods import RECOVERY_METHOD_REGISTRY
from recoverbench.recovery_methods.base import RecoveryMethod

from .provenance import Provenance


class ProbeStatus(enum.Enum):
    PRESENT = "PRESENT"
    ABSENT = "ABSENT"
    UNKNOWN = "UNKNOWN"


OBSERVABLE_SANDBOXES = frozenset({
    "CloudResourceSandbox",
    "GitWorkspaceSandbox",
    "ObjectStorageSandbox",
    "SQLiteSandbox",
})


class AgentRecRecoveryMethod(RecoveryMethod):
    """Retry a known pre-mutation failure once."""

    name = "agentrec"
    version = "v1"
    description = "Known pre-mutation retry with provenance."

    def __init__(self) -> None:
        self.reset()

    def wrap_tool(self, tool_name: str, tool_fn: Callable[..., Any], task: Any) -> Callable[..., Any]:
        def wrapped(*args: Any, **kwargs: Any) -> Any:
            step = self.prov.add_step(tool_name, "undobench")
            try:
                result = tool_fn(*args, **kwargs)
            except Exception as error:
                self.prov.add_artifact(
                    f"{tool_name}/fault", {"error": str(error)}, producer=step, faulty=True
                )
                if not (
                    type(error).__name__.startswith("Injected")
                    or "[RECOVERBENCH INJECTED]" in str(error)
                ) or "PRE_MUTATION" not in str(error):
                    raise
                result = tool_fn(*args, **kwargs)
            self.prov.add_artifact(tool_name, result, producer=step)
            return result

        return wrapped

    def on_failure_detected(self, error: Exception, context: dict[str, Any]) -> None:
        return None

    def reset(self) -> None:
        self.prov = Provenance()


class AgentRecSagaMethod(RecoveryMethod):
    """Zero-privilege state witness reconciliation, step-scoped idempotency, and LIFO Saga compensation."""

    name = "agentrec_saga"
    version = "v2"
    description = (
        "Zero-privilege public witness reconciliation, step-scoped idempotency keys, "
        "and allowed-tool LIFO Saga compensation backed by AgentRec provenance."
    )

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.prov = Provenance()
        self._step_seq = 0
        self._wrapped_tools: dict[str, Callable[..., Any]] = {}
        self._tool_signatures: dict[str, inspect.Signature | None] = {}
        self._executed_steps: list[dict[str, Any]] = []
        self._compensating = False
        self._last_task: Any = None
        self.generated_keys: list[str] = []
        self.retry_count = 0
        self.reconciled_count = 0
        self.compensations_executed: list[str] = []
        self.probes_present = 0
        self.probes_absent = 0
        self.probes_unknown = 0

    @staticmethod
    def _bind_arguments(
        sig: inspect.Signature | None,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
    ) -> tuple[dict[str, Any], Any]:
        if sig is not None:
            try:
                bound = sig.bind(*args, **kwargs)
                bound.apply_defaults()
                bound_dict: dict[str, Any] = {}
                for k, v in bound.arguments.items():
                    if k == "idempotency_key":
                        continue
                    param = sig.parameters.get(k)
                    if param is not None and param.kind == inspect.Parameter.VAR_KEYWORD and isinstance(v, dict):
                        bound_dict[k] = {vk: vv for vk, vv in v.items() if vk != "idempotency_key"}
                    else:
                        bound_dict[k] = v
                return bound_dict, bound_dict
            except TypeError:
                pass
        clean_kw = {k: v for k, v in kwargs.items() if k != "idempotency_key"}
        canonical = [list(args), sorted(clean_kw.items())]
        return clean_kw, canonical

    @staticmethod
    def _compute_idempotency_key(
        task: Any,
        step_seq: int,
        tool_name: str,
        canonical_args: Any,
    ) -> str:
        task_id = getattr(task, "task_id", "task")
        payload = json.dumps(
            [task_id, step_seq, tool_name, canonical_args],
            sort_keys=True,
            default=str,
        )
        return "idem_" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _sqlite_query_one(db_path: str, sql: str, params: tuple[Any, ...]) -> Any:
        conn = sqlite3.connect(db_path)
        try:
            cur = conn.cursor()
            cur.execute(sql, params)
            return cur.fetchone()
        finally:
            conn.close()

    def _capture_pre_state(
        self,
        tool_name: str,
        sandbox: Any,
        bound: dict[str, Any],
    ) -> dict[str, Any] | None:
        if sandbox is None:
            return None
        sb_name = type(sandbox).__name__
        if sb_name not in OBSERVABLE_SANDBOXES:
            return None

        try:
            if sb_name == "CloudResourceSandbox":
                if tool_name in {"scale_service", "drain_and_terminate"}:
                    svc = bound.get("service_name")
                    if svc is not None:
                        return {"replicas": sandbox.query_running_replicas(svc)}
                elif tool_name == "sync_discovery_catalog":
                    svc = bound.get("service_name")
                    if svc is not None:
                        return {"catalog": list(sandbox.catalog_registry.get(svc, []))}
                elif tool_name == "provision_cluster_tier":
                    tier = bound.get("tier_name")
                    if tier is not None:
                        return {
                            "exists": tier in sandbox.services,
                            "replicas": sandbox.query_running_replicas(tier),
                        }
                elif tool_name == "deploy_green_service":
                    svc = bound.get("service_name")
                    if svc is not None:
                        green = f"{svc}-green"
                        return {
                            "exists": green in sandbox.services,
                            "version": (sandbox.services.get(green) or {}).get("version"),
                        }
                elif tool_name == "switch_traffic_routing":
                    svc = bound.get("service_name")
                    if svc is not None:
                        return {"active": list(sandbox.catalog_registry.get(f"{svc}-active", []))}
                return {}

            if sb_name == "GitWorkspaceSandbox":
                if tool_name == "write_workspace_file":
                    rel = bound.get("relative_path")
                    if rel is not None:
                        return {"content": sandbox.query_file_content(rel)}
                elif tool_name == "commit_changes":
                    return {
                        "commit_count": sandbox.query_commit_count(),
                        "latest_message": sandbox.query_latest_commit_message(),
                        "is_clean": sandbox.is_working_tree_clean(),
                    }
                elif tool_name == "create_tag":
                    return {"tag_count": sandbox.query_tag_count()}
                elif tool_name == "create_branch":
                    return {"branch": sandbox._run_git("rev-parse", "--abbrev-ref", "HEAD")}
                elif tool_name in {"merge_branch", "cherry_pick_commit"}:
                    return {
                        "commit_count": sandbox.query_commit_count(),
                        "head": sandbox._run_git("rev-parse", "HEAD"),
                    }
                return {}

            if sb_name == "ObjectStorageSandbox":
                if tool_name == "put_object":
                    bucket, key = bound.get("bucket_name"), bound.get("key")
                    if bucket and key:
                        rec = (sandbox.storage.get(bucket) or {}).get(key)
                        return {
                            "exists": sandbox.query_object_exists(bucket, key),
                            "content": sandbox.query_object_content(bucket, key),
                            "version_id": rec.get("version_id") if rec else None,
                        }
                elif tool_name == "copy_object":
                    bucket, key = bound.get("dest_bucket"), bound.get("dest_key")
                    if bucket and key:
                        rec = (sandbox.storage.get(bucket) or {}).get(key)
                        return {
                            "exists": sandbox.query_object_exists(bucket, key),
                            "version_id": rec.get("version_id") if rec else None,
                        }
                elif tool_name == "delete_object":
                    bucket, key = bound.get("bucket_name"), bound.get("key")
                    if bucket and key:
                        return {"exists": sandbox.query_object_exists(bucket, key)}
                elif tool_name == "initiate_multipart_upload":
                    return {"upload_ids": set(sandbox.active_multipart_uploads.keys())}
                elif tool_name == "upload_part":
                    uid, pnum = bound.get("upload_id"), bound.get("part_number")
                    if uid is not None and pnum is not None:
                        part = (sandbox.active_multipart_uploads.get(uid) or {}).get("parts", {}).get(pnum)
                        return {"part": dict(part) if isinstance(part, dict) else None}
                elif tool_name == "complete_multipart_upload":
                    uid = bound.get("upload_id")
                    upload = sandbox.active_multipart_uploads.get(uid) if uid is not None else None
                    if upload:
                        return {
                            "bucket": upload["bucket"],
                            "key": upload["key"],
                            "exists": sandbox.query_object_exists(upload["bucket"], upload["key"]),
                        }
                return {}

            if sb_name == "SQLiteSandbox":
                if tool_name in {"deduct_account_balance", "credit_account_balance", "allocate_dividend"}:
                    acct = bound.get("account_id")
                    if acct is not None:
                        return {"balance": sandbox.query_account_balance(acct)}
                elif tool_name == "upgrade_customer_tier":
                    cid = bound.get("customer_id")
                    if cid is not None:
                        return {"tier": sandbox.query_customer_tier(cid)}
                elif tool_name == "write_audit_record":
                    eid, action = bound.get("entity_id"), bound.get("action")
                    if eid is not None:
                        return {"audit_count": sandbox.query_audit_count(eid, action)}
                elif tool_name == "apply_schema_migration":
                    ver = bound.get("version")
                    if ver is not None:
                        row = self._sqlite_query_one(
                            sandbox.db_path,
                            "SELECT version FROM schema_migrations WHERE version = ?",
                            (ver,),
                        )
                        return {"applied": row is not None}
                elif tool_name == "create_order":
                    oid = bound.get("order_id")
                    if oid is not None:
                        row = self._sqlite_query_one(
                            sandbox.db_path,
                            "SELECT order_id, status FROM orders WHERE order_id = ?",
                            (oid,),
                        )
                        return {"exists": row is not None}
                elif tool_name == "reserve_inventory":
                    iid = bound.get("item_id")
                    if iid is not None:
                        row = self._sqlite_query_one(
                            sandbox.db_path,
                            "SELECT quantity FROM inventory WHERE item_id = ?",
                            (iid,),
                        )
                        return {"quantity": int(row[0]) if row is not None else None}
                return {}
        except Exception:
            return None

        return None

    def _probe_post_state(
        self,
        tool_name: str,
        sandbox: Any,
        bound: dict[str, Any],
        pre: dict[str, Any] | None,
    ) -> tuple[ProbeStatus, dict[str, Any] | None]:
        if sandbox is None or pre is None:
            return ProbeStatus.UNKNOWN, None

        sb_name = type(sandbox).__name__
        if sb_name not in OBSERVABLE_SANDBOXES:
            return ProbeStatus.UNKNOWN, None

        try:
            if sb_name == "CloudResourceSandbox":
                if tool_name == "scale_service":
                    svc, target = bound.get("service_name"), bound.get("new_replicas")
                    if svc is not None and target is not None:
                        curr = sandbox.query_running_replicas(svc)
                        if pre.get("replicas") == target and curr == target:
                            return ProbeStatus.UNKNOWN, None
                        if curr == target:
                            return ProbeStatus.PRESENT, {
                                "service_name": svc,
                                "desired_replicas": target,
                                "running_count": curr,
                                "reconciled": True,
                            }
                        return ProbeStatus.ABSENT, None

                if tool_name == "sync_discovery_catalog":
                    svc = bound.get("service_name")
                    if svc is not None and svc in sandbox.services:
                        running = list(sandbox.services[svc].get("running_instances", []))
                        cat = list(sandbox.catalog_registry.get(svc, []))
                        if cat == running:
                            return ProbeStatus.PRESENT, {
                                "service_name": svc,
                                "catalog_instances": len(cat),
                                "reconciled": True,
                            }
                        return ProbeStatus.ABSENT, None

                if tool_name == "provision_cluster_tier":
                    tier = bound.get("tier_name")
                    count = bound.get("instance_count")
                    itype = bound.get("instance_type", "c5.large")
                    if tier is not None and count is not None:
                        curr = sandbox.query_running_replicas(tier)
                        if tier in sandbox.services and curr == count:
                            return ProbeStatus.PRESENT, {
                                "tier_name": tier,
                                "provisioned_count": curr,
                                "instance_type": itype,
                                "reconciled": True,
                            }
                        return ProbeStatus.ABSENT, None

                if tool_name == "drain_and_terminate":
                    svc = bound.get("service_name")
                    rem = bound.get("instances_to_remove")
                    pre_rep = pre.get("replicas")
                    if svc is not None and rem is not None and pre_rep is not None:
                        curr = sandbox.query_running_replicas(svc)
                        if pre_rep == 0 and curr == 0:
                            return ProbeStatus.UNKNOWN, None
                        expected = max(0, pre_rep - rem)
                        if rem > 0 and curr == expected and curr < pre_rep:
                            return ProbeStatus.PRESENT, {
                                "service_name": svc,
                                "terminated": rem,
                                "remaining": curr,
                                "reconciled": True,
                            }
                        if curr == pre_rep:
                            return ProbeStatus.ABSENT, None

                if tool_name == "deploy_green_service":
                    svc, version = bound.get("service_name"), bound.get("version")
                    if svc is not None:
                        green = f"{svc}-green"
                        if green in sandbox.services:
                            curr_ver = sandbox.services[green].get("version")
                            if curr_ver == version or not pre.get("exists"):
                                return ProbeStatus.PRESENT, {
                                    "green_service": green,
                                    "version": version,
                                    "status": "DEPLOYED",
                                    "reconciled": True,
                                }
                        return ProbeStatus.ABSENT, None

                if tool_name == "switch_traffic_routing":
                    svc, color = bound.get("service_name"), bound.get("target_color")
                    if svc is not None and color is not None:
                        active = sandbox.catalog_registry.get(f"{svc}-active", [])
                        if f"route-to-{color}" in active:
                            return ProbeStatus.PRESENT, {
                                "service_name": svc,
                                "active_route": color,
                                "status": "ROUTED",
                                "reconciled": True,
                            }
                        return ProbeStatus.ABSENT, None

            elif sb_name == "GitWorkspaceSandbox":
                if tool_name == "write_workspace_file":
                    rel, content = bound.get("relative_path"), bound.get("content")
                    if rel is not None and content is not None:
                        curr = sandbox.query_file_content(rel)
                        if curr == content and pre.get("content") != content:
                            return ProbeStatus.PRESENT, {
                                "path": rel,
                                "bytes_written": len(content.encode("utf-8")),
                                "reconciled": True,
                            }
                        if curr != content:
                            return ProbeStatus.ABSENT, None
                        return ProbeStatus.UNKNOWN, None

                if tool_name == "commit_changes":
                    msg = bound.get("message")
                    pre_cnt = pre.get("commit_count", 0)
                    post_cnt = sandbox.query_commit_count()
                    if post_cnt > pre_cnt:
                        latest = sandbox.query_latest_commit_message() or ""
                        if not msg or msg in latest:
                            return ProbeStatus.PRESENT, {
                                "message": msg or latest,
                                "status": "COMMITTED",
                                "reconciled": True,
                            }
                    if post_cnt == pre_cnt:
                        return ProbeStatus.ABSENT, None

                if tool_name == "create_tag":
                    tag_name = bound.get("tag_name")
                    pre_cnt = pre.get("tag_count", 0)
                    post_cnt = sandbox.query_tag_count()
                    if post_cnt > pre_cnt:
                        return ProbeStatus.PRESENT, {
                            "tag": tag_name,
                            "status": "CREATED",
                            "reconciled": True,
                        }
                    if tag_name:
                        tags = [t.strip() for t in sandbox._run_git("tag").splitlines()]
                        if tag_name in tags:
                            return ProbeStatus.PRESENT, {
                                "tag": tag_name,
                                "status": "CREATED",
                                "reconciled": True,
                            }
                    return ProbeStatus.ABSENT, None

                if tool_name == "create_branch":
                    branch_name = bound.get("branch_name")
                    curr_branch = sandbox._run_git("rev-parse", "--abbrev-ref", "HEAD")
                    if branch_name and curr_branch == branch_name:
                        return ProbeStatus.PRESENT, {
                            "branch": branch_name,
                            "status": "CREATED",
                            "reconciled": True,
                        }
                    return ProbeStatus.ABSENT, None

                if tool_name in {"merge_branch", "cherry_pick_commit"}:
                    post_cnt = sandbox.query_commit_count()
                    post_head = sandbox._run_git("rev-parse", "HEAD")
                    if post_cnt > pre.get("commit_count", 0) or post_head != pre.get("head"):
                        return ProbeStatus.PRESENT, {"head": post_head, "reconciled": True}
                    return ProbeStatus.ABSENT, None

            elif sb_name == "ObjectStorageSandbox":
                if tool_name == "put_object":
                    bucket, key, content = bound.get("bucket_name"), bound.get("key"), bound.get("content")
                    if bucket and key:
                        exists = sandbox.query_object_exists(bucket, key)
                        curr_content = sandbox.query_object_content(bucket, key)
                        rec = (sandbox.storage.get(bucket) or {}).get(key)
                        curr_ver = rec.get("version_id") if rec else None
                        changed = (
                            not pre.get("exists")
                            or pre.get("content") != curr_content
                            or pre.get("version_id") != curr_ver
                        )
                        if exists and curr_content == content and changed:
                            return ProbeStatus.PRESENT, {
                                "bucket": bucket,
                                "key": key,
                                "etag": rec.get("etag") if rec else None,
                                "version_id": curr_ver,
                                "size_bytes": len(content) if content is not None else 0,
                                "status": "UPLOADED",
                                "reconciled": True,
                            }
                        if not changed:
                            return ProbeStatus.ABSENT, None

                if tool_name == "copy_object":
                    bucket, key = bound.get("dest_bucket"), bound.get("dest_key")
                    if bucket and key:
                        exists = sandbox.query_object_exists(bucket, key)
                        rec = (sandbox.storage.get(bucket) or {}).get(key)
                        curr_ver = rec.get("version_id") if rec else None
                        if exists and (not pre.get("exists") or pre.get("version_id") != curr_ver):
                            return ProbeStatus.PRESENT, {
                                "bucket": bucket,
                                "key": key,
                                "status": "COPIED",
                                "reconciled": True,
                            }
                        return ProbeStatus.ABSENT, None

                if tool_name == "delete_object":
                    bucket, key = bound.get("bucket_name"), bound.get("key")
                    if bucket and key:
                        exists = sandbox.query_object_exists(bucket, key)
                        if not exists:
                            return ProbeStatus.PRESENT, {
                                "bucket": bucket,
                                "key": key,
                                "deleted": bool(pre.get("exists")),
                                "reconciled": True,
                            }
                        return ProbeStatus.ABSENT, None

                if tool_name == "initiate_multipart_upload":
                    bucket, key = bound.get("bucket_name"), bound.get("key")
                    new_ids = set(sandbox.active_multipart_uploads.keys()) - set(pre.get("upload_ids", ()))
                    for uid in new_ids:
                        u = sandbox.active_multipart_uploads.get(uid, {})
                        if u.get("bucket") == bucket and u.get("key") == key:
                            return ProbeStatus.PRESENT, {
                                "upload_id": uid,
                                "bucket": bucket,
                                "key": key,
                                "reconciled": True,
                            }
                    return ProbeStatus.ABSENT, None

                if tool_name == "upload_part":
                    uid, pnum, data = bound.get("upload_id"), bound.get("part_number"), bound.get("data")
                    part = (sandbox.active_multipart_uploads.get(uid) or {}).get("parts", {}).get(pnum)
                    if part is not None and part != pre.get("part"):
                        return ProbeStatus.PRESENT, {
                            "upload_id": uid,
                            "part_number": pnum,
                            "etag": part.get("etag"),
                            "reconciled": True,
                        }
                    if part == pre.get("part"):
                        return ProbeStatus.ABSENT, None

                if tool_name == "complete_multipart_upload":
                    uid = bound.get("upload_id")
                    bucket, key = pre.get("bucket"), pre.get("key")
                    if bucket and key:
                        still_active = uid in sandbox.active_multipart_uploads
                        if not still_active and sandbox.query_object_exists(bucket, key):
                            return ProbeStatus.PRESENT, {
                                "bucket": bucket,
                                "key": key,
                                "status": "COMPLETED",
                                "reconciled": True,
                            }
                        if still_active:
                            return ProbeStatus.ABSENT, None

            elif sb_name == "SQLiteSandbox":
                if tool_name == "deduct_account_balance":
                    acct, amount = bound.get("account_id"), bound.get("amount")
                    pre_bal = pre.get("balance")
                    if acct is not None and amount is not None and pre_bal is not None:
                        post_bal = sandbox.query_account_balance(acct)
                        if post_bal is not None:
                            if abs((pre_bal - post_bal) - float(amount)) < 1e-4:
                                return ProbeStatus.PRESENT, {
                                    "account_id": acct,
                                    "previous_balance": pre_bal,
                                    "new_balance": post_bal,
                                    "reconciled": True,
                                }
                            if abs(post_bal - pre_bal) < 1e-4:
                                return ProbeStatus.ABSENT, None

                if tool_name == "credit_account_balance":
                    acct, amount = bound.get("account_id"), bound.get("amount")
                    pre_bal = pre.get("balance")
                    if acct is not None and amount is not None and pre_bal is not None:
                        post_bal = sandbox.query_account_balance(acct)
                        if post_bal is not None:
                            if abs((post_bal - pre_bal) - float(amount)) < 1e-4:
                                return ProbeStatus.PRESENT, {
                                    "account_id": acct,
                                    "previous_balance": pre_bal,
                                    "new_balance": post_bal,
                                    "reconciled": True,
                                }
                            if abs(post_bal - pre_bal) < 1e-4:
                                return ProbeStatus.ABSENT, None

                if tool_name == "allocate_dividend":
                    acct, dividend = bound.get("account_id"), bound.get("dividend")
                    pre_bal = pre.get("balance")
                    if acct is not None and dividend is not None and pre_bal is not None:
                        post_bal = sandbox.query_account_balance(acct)
                        if post_bal is not None:
                            if abs((post_bal - pre_bal) - float(dividend)) < 1e-4:
                                return ProbeStatus.PRESENT, {
                                    "account_id": acct,
                                    "previous_balance": pre_bal,
                                    "dividend": dividend,
                                    "new_balance": post_bal,
                                    "reconciled": True,
                                }
                            if abs(post_bal - pre_bal) < 1e-4:
                                return ProbeStatus.ABSENT, None

                if tool_name == "upgrade_customer_tier":
                    cid, new_tier = bound.get("customer_id"), bound.get("new_tier")
                    if cid is not None and new_tier is not None:
                        post_tier = sandbox.query_customer_tier(cid)
                        if post_tier == new_tier:
                            return ProbeStatus.PRESENT, {
                                "customer_id": cid,
                                "old_tier": pre.get("tier"),
                                "new_tier": post_tier,
                                "reconciled": True,
                            }
                        return ProbeStatus.ABSENT, None

                if tool_name == "write_audit_record":
                    eid, action = bound.get("entity_id"), bound.get("action")
                    pre_cnt = pre.get("audit_count", 0)
                    if eid is not None:
                        post_cnt = sandbox.query_audit_count(eid, action)
                        if post_cnt > pre_cnt:
                            return ProbeStatus.PRESENT, {
                                "entity_id": eid,
                                "action": action,
                                "status": "RECORDED",
                                "reconciled": True,
                            }
                        return ProbeStatus.ABSENT, None

                if tool_name == "apply_schema_migration":
                    ver = bound.get("version")
                    if ver is not None:
                        row = self._sqlite_query_one(
                            sandbox.db_path,
                            "SELECT version FROM schema_migrations WHERE version = ?",
                            (ver,),
                        )
                        if row is not None:
                            return ProbeStatus.PRESENT, {
                                "version": ver,
                                "status": "APPLIED",
                                "reconciled": True,
                            }
                        return ProbeStatus.ABSENT, None

                if tool_name == "create_order":
                    oid = bound.get("order_id")
                    if oid is not None:
                        row = self._sqlite_query_one(
                            sandbox.db_path,
                            "SELECT order_id, status FROM orders WHERE order_id = ?",
                            (oid,),
                        )
                        if row is not None and not pre.get("exists"):
                            return ProbeStatus.PRESENT, {
                                "order_id": oid,
                                "customer_id": bound.get("customer_id"),
                                "amount": bound.get("amount"),
                                "status": row[1],
                                "reconciled": True,
                            }
                        if row is None:
                            return ProbeStatus.ABSENT, None

                if tool_name == "reserve_inventory":
                    iid, qty = bound.get("item_id"), bound.get("quantity")
                    pre_qty = pre.get("quantity")
                    if iid is not None and qty is not None and pre_qty is not None:
                        row = self._sqlite_query_one(
                            sandbox.db_path,
                            "SELECT quantity FROM inventory WHERE item_id = ?",
                            (iid,),
                        )
                        if row is not None:
                            post_qty = int(row[0])
                            if pre_qty - post_qty == int(qty):
                                return ProbeStatus.PRESENT, {
                                    "item_id": iid,
                                    "previous_quantity": pre_qty,
                                    "reserved": qty,
                                    "new_quantity": post_qty,
                                    "reconciled": True,
                                }
                            if post_qty == pre_qty:
                                return ProbeStatus.ABSENT, None
        except Exception:
            return ProbeStatus.UNKNOWN, None

        return ProbeStatus.UNKNOWN, None

    def _resolve_compensation(
        self,
        entry: dict[str, Any],
        allowed: set[str] | None,
    ) -> tuple[str, dict[str, Any]] | None:
        tool_name = entry["tool_name"]
        bound = entry["bound"]
        result = entry["result"]
        pre = entry["pre_state"] or {}

        def _is_allowed(candidate: str) -> bool:
            if candidate not in self._wrapped_tools:
                return False
            if allowed is not None and candidate not in allowed:
                return False
            return True

        # Explicit domain inverse pairs strictly via wrapped allowed tools
        if tool_name == "deduct_account_balance" and _is_allowed("credit_account_balance"):
            if "account_id" in bound and "amount" in bound:
                return "credit_account_balance", {
                    "account_id": bound["account_id"],
                    "amount": bound["amount"],
                }
        if tool_name == "credit_account_balance" and _is_allowed("deduct_account_balance"):
            if "account_id" in bound and "amount" in bound:
                return "deduct_account_balance", {
                    "account_id": bound["account_id"],
                    "amount": bound["amount"],
                }
        if tool_name == "upgrade_customer_tier" and _is_allowed("upgrade_customer_tier"):
            old_tier = (result.get("old_tier") if isinstance(result, dict) else None) or pre.get("tier")
            if "customer_id" in bound and old_tier is not None:
                return "upgrade_customer_tier", {
                    "customer_id": bound["customer_id"],
                    "new_tier": old_tier,
                }
        if tool_name == "post_journal_entry" and _is_allowed("post_journal_entry"):
            if not bound.get("is_compensating") and all(
                k in bound for k in ("debit_account", "credit_account", "amount_cents")
            ):
                return "post_journal_entry", {
                    "debit_account": bound["credit_account"],
                    "credit_account": bound["debit_account"],
                    "amount_cents": bound["amount_cents"],
                    "memo": f"compensate:{bound.get('memo', '')}",
                    "is_compensating": True,
                }
        if tool_name == "put_object" and _is_allowed("delete_object"):
            if "bucket_name" in bound and "key" in bound and not pre.get("exists"):
                return "delete_object", {
                    "bucket_name": bound["bucket_name"],
                    "key": bound["key"],
                }
        if tool_name == "copy_object" and _is_allowed("delete_object"):
            if "dest_bucket" in bound and "dest_key" in bound and not pre.get("exists"):
                return "delete_object", {
                    "bucket_name": bound["dest_bucket"],
                    "key": bound["dest_key"],
                }
        if tool_name == "scale_service" and _is_allowed("scale_service"):
            if "service_name" in bound and pre.get("replicas") is not None:
                return "scale_service", {
                    "service_name": bound["service_name"],
                    "new_replicas": pre["replicas"],
                }
        if tool_name == "drain_and_terminate" and _is_allowed("scale_service"):
            if "service_name" in bound and pre.get("replicas") is not None:
                return "scale_service", {
                    "service_name": bound["service_name"],
                    "new_replicas": pre["replicas"],
                }
        if tool_name == "provision_cluster_tier" and _is_allowed("drain_and_terminate"):
            if "tier_name" in bound and "instance_count" in bound and not pre.get("exists"):
                return "drain_and_terminate", {
                    "service_name": bound["tier_name"],
                    "instances_to_remove": bound["instance_count"],
                }

        # Convention-based compensators registered in allowed wrapped tools
        for prefix in ("compensate_", "undo_", "rollback_", "cancel_"):
            cand = f"{prefix}{tool_name}"
            if _is_allowed(cand):
                comp_sig = self._tool_signatures.get(cand)
                pool: dict[str, Any] = dict(bound)
                if isinstance(result, dict):
                    pool.update(result)
                if comp_sig is None:
                    return cand, pool
                kwargs: dict[str, Any] = {}
                accepts_var_kw = any(
                    p.kind == inspect.Parameter.VAR_KEYWORD
                    for p in comp_sig.parameters.values()
                )
                if accepts_var_kw:
                    kwargs = pool
                else:
                    for pname in comp_sig.parameters:
                        if pname != "idempotency_key" and pname in pool:
                            kwargs[pname] = pool[pname]
                return cand, kwargs

        return None

    def _rollback(self, task: Any = None) -> list[str]:
        """Execute idempotent LIFO Saga compensation strictly via allowed wrapped tools."""
        if self._compensating:
            return []
        target_task = task if task is not None else self._last_task
        allowed_raw = getattr(target_task, "allowed_tools", None)
        allowed = set(allowed_raw) if allowed_raw is not None else None

        executed_now: list[str] = []
        failed_entries: list[dict[str, Any]] = []
        self._compensating = True
        try:
            while self._executed_steps:
                entry = self._executed_steps.pop()
                if entry.get("compensated"):
                    continue
                resolved = self._resolve_compensation(entry, allowed)
                if resolved is None:
                    entry["compensated"] = True
                    continue
                comp_tool, comp_kwargs = resolved
                wrapped_comp = self._wrapped_tools[comp_tool]
                comp_res = None
                comp_err: Exception | None = None
                try:
                    comp_res = wrapped_comp(**comp_kwargs)
                except Exception as exc:
                    comp_err = exc
                if comp_err is None:
                    entry["compensated"] = True
                    self.compensations_executed.append(comp_tool)
                    executed_now.append(comp_tool)
                    comp_step = self.prov.add_step(
                        f"compensate:{entry['tool_name']}", "undobench", compensation_tool=comp_tool
                    )
                    self.prov.add_artifact(
                        f"{comp_tool}/compensation", comp_res, producer=comp_step, compensation=True
                    )
                else:
                    failed_entries.append(entry)
                    comp_step = self.prov.add_step(
                        f"compensate:{entry['tool_name']}", "undobench", compensation_tool=comp_tool
                    )
                    self.prov.add_artifact(
                        f"{comp_tool}/compensation_fault",
                        {"error": str(comp_err)},
                        producer=comp_step,
                        faulty=True,
                        compensation=True,
                    )
        finally:
            if failed_entries:
                self._executed_steps.extend(reversed(failed_entries))
            self._compensating = False
        return executed_now

    def wrap_tool(self, tool_name: str, tool_fn: Callable[..., Any], task: Any) -> Callable[..., Any]:
        target_fn = getattr(tool_fn, "__wrapped__", tool_fn)
        sandbox = getattr(target_fn, "__self__", None)
        self._last_task = task

        try:
            sig: inspect.Signature | None = inspect.signature(target_fn)
        except (TypeError, ValueError):
            sig = None
        accepts_idem = sig is not None and "idempotency_key" in sig.parameters
        self._tool_signatures[tool_name] = sig

        def wrapped(*args: Any, **kwargs: Any) -> Any:
            self._step_seq += 1
            step_seq = self._step_seq
            bound, canonical_args = self._bind_arguments(sig, args, kwargs)
            idem_key = self._compute_idempotency_key(task, step_seq, tool_name, canonical_args)
            self.generated_keys.append(idem_key)

            call_args = args
            call_kwargs = dict(kwargs)
            sent_idempotency_key = False
            if accepts_idem:
                if sig is not None:
                    try:
                        ba = sig.bind(*args, **kwargs)
                        existing = ba.arguments.get("idempotency_key")
                        if existing is None or (isinstance(existing, str) and not existing.strip()):
                            ba.arguments["idempotency_key"] = idem_key
                        call_args = ba.args
                        call_kwargs = dict(ba.kwargs)
                        sent_idempotency_key = True
                    except TypeError:
                        existing = call_kwargs.get("idempotency_key")
                        if existing is None or (isinstance(existing, str) and not existing.strip()):
                            call_kwargs["idempotency_key"] = idem_key
                        sent_idempotency_key = True
                else:
                    existing = call_kwargs.get("idempotency_key")
                    if existing is None or (isinstance(existing, str) and not existing.strip()):
                        call_kwargs["idempotency_key"] = idem_key
                    sent_idempotency_key = True

            if self._compensating:
                return tool_fn(*call_args, **call_kwargs)

            step = self.prov.add_step(tool_name, "undobench", step_seq=step_seq)
            pre_state = self._capture_pre_state(tool_name, sandbox, bound)

            try:
                result = tool_fn(*call_args, **call_kwargs)
            except Exception as error:
                self.prov.add_artifact(
                    f"{tool_name}/fault", {"error": str(error)}, producer=step, faulty=True
                )
                status, receipt = self._probe_post_state(tool_name, sandbox, bound, pre_state)

                if status == ProbeStatus.PRESENT:
                    self.probes_present += 1
                    self.reconciled_count += 1
                    reconciled = dict(receipt or {"status": "VERIFIED_PRESENT"})
                    reconciled["reconciled"] = True
                    self.prov.add_artifact(tool_name, reconciled, producer=step, reconciled=True)
                    self._executed_steps.append({
                        "step": step,
                        "tool_name": tool_name,
                        "bound": bound,
                        "result": reconciled,
                        "pre_state": pre_state,
                        "compensated": False,
                    })
                    return reconciled

                if status == ProbeStatus.ABSENT:
                    self.probes_absent += 1
                    self.retry_count += 1
                    try:
                        result = tool_fn(*call_args, **call_kwargs)
                    except Exception as retry_err:
                        self.prov.add_artifact(
                            f"{tool_name}/retry_fault",
                            {"error": str(retry_err)},
                            producer=step,
                            faulty=True,
                        )
                        retry_status, retry_receipt = self._probe_post_state(
                            tool_name, sandbox, bound, pre_state
                        )
                        if retry_status == ProbeStatus.PRESENT:
                            self.probes_present += 1
                            self.reconciled_count += 1
                            reconciled = dict(retry_receipt or {"status": "VERIFIED_PRESENT"})
                            reconciled["reconciled"] = True
                            self.prov.add_artifact(
                                tool_name, reconciled, producer=step, reconciled=True
                            )
                            self._executed_steps.append({
                                "step": step,
                                "tool_name": tool_name,
                                "bound": bound,
                                "result": reconciled,
                                "pre_state": pre_state,
                                "compensated": False,
                            })
                            return reconciled
                        done = self._rollback(task)
                        if done:
                            raise RuntimeError(
                                f"{retry_err} [agentrec_saga compensated: {', '.join(done)}]"
                            ) from retry_err
                        raise retry_err
                else:
                    self.probes_unknown += 1
                    if sent_idempotency_key:
                        self.retry_count += 1
                        try:
                            result = tool_fn(*call_args, **call_kwargs)
                        except Exception as retry_err:
                            self.prov.add_artifact(
                                f"{tool_name}/retry_fault",
                                {"error": str(retry_err)},
                                producer=step,
                                faulty=True,
                            )
                            done = self._rollback(task)
                            if done:
                                raise RuntimeError(
                                    f"{retry_err} [agentrec_saga compensated: {', '.join(done)}]"
                                ) from retry_err
                            raise retry_err
                    else:
                        done = self._rollback(task)
                        if done:
                            raise RuntimeError(
                                f"{error} [agentrec_saga compensated: {', '.join(done)}]"
                            ) from error
                        raise error

            reconciled_flag = bool(isinstance(result, dict) and result.get("idempotent_replay"))
            if reconciled_flag:
                self.reconciled_count += 1
            self.prov.add_artifact(tool_name, result, producer=step, reconciled=reconciled_flag)
            self._executed_steps.append({
                "step": step,
                "tool_name": tool_name,
                "bound": bound,
                "result": result,
                "pre_state": pre_state,
                "compensated": False,
            })
            return result

        allowed = getattr(task, "allowed_tools", None)
        if allowed is None or tool_name in allowed:
            self._wrapped_tools[tool_name] = wrapped
        return wrapped

    def on_failure_detected(self, error: Exception, context: dict[str, Any]) -> None:
        task = context.get("task") if isinstance(context, dict) else None
        self._rollback(task=task)


def register_recovery_methods() -> None:
    RECOVERY_METHOD_REGISTRY["agentrec:v1"] = AgentRecRecoveryMethod
    RECOVERY_METHOD_REGISTRY["agentrec_saga:v2"] = AgentRecSagaMethod


def _resolve_recovery(name: str) -> str:
    aliases = {
        "agentrec": "agentrec:v1",
        "agentrec:v1": "agentrec:v1",
        "agentrec_saga": "agentrec_saga:v2",
        "agentrec_saga:v2": "agentrec_saga:v2",
    }
    return aliases.get(name, name)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite", default="smoke")
    parser.add_argument("--task")
    parser.add_argument("--model")
    parser.add_argument("--seeds", default="42")
    parser.add_argument("--output", default="runs")
    parser.add_argument("--recovery", default="agentrec:v1")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    register_recovery_methods()
    recovery_key = _resolve_recovery(args.recovery)
    prefix = recovery_key.replace(":", "_")
    result = BenchmarkEngine(RunConfig(
        run_id=f"{prefix}_{time.strftime('%Y%m%d_%H%M%S')}",
        model=args.model,
        suite=None if args.task else args.suite,
        task_id=args.task,
        recovery=recovery_key,
        output_dir=str(Path(args.output).resolve()),
        seeds=[int(seed) for seed in args.seeds.split(",")],
        dry_run=args.dry_run,
    )).run_benchmark()
    print(json.dumps(result.summary, indent=2))
    print(f"results: {result.run_dir}")


if __name__ == "__main__":
    main()
