"""
RUM Operations (Journey Monitoring) resource manager for dd-demo-toolkit.

Reads rum_operations.yaml and creates the UI-style operations (start, success,
failure, optional abandonment) against the vertical's RUM application.
"""

import logging
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from dd_demo_toolkit.utils.dd_api import DatadogAPIClient

logger = logging.getLogger(__name__)

OPERATIONS_ENDPOINT = "/api/v2/rum/operations"
APPLICATIONS_ENDPOINT = "/api/v2/rum/applications"


class RUMOperationManager:
    """Manages deployment and lifecycle of RUM operations (journeys)."""

    def deploy(
        self,
        vertical_path: str,
        api_client: DatadogAPIClient,
        tags: Optional[Dict[str, str]] = None,
        dry_run: bool = False,
        vertical_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        result = {
            "created_ids": [],
            "created_names": [],
            "errors": [],
            "total_created": 0,
            "total_errors": 0,
        }
        path = Path(vertical_path)
        ops_file = path / "rum_operations.yaml"
        if not ops_file.exists():
            logger.info(f"No rum_operations.yaml found at {ops_file}")
            return result
        vertical_name = vertical_name or path.name

        try:
            config = yaml.safe_load(ops_file.read_text()) or {}
        except (yaml.YAMLError, IOError) as e:
            result["errors"].append(f"Failed to read rum_operations.yaml: {e}")
            result["total_errors"] += 1
            return result
        ops = config if isinstance(config, list) else config.get("rum_operations", [])
        if not ops:
            return result

        app_id = None
        if not dry_run:
            try:
                app_id = self._resolve_app_id(path, api_client)
            except RuntimeError as e:
                result["errors"].append(str(e))
                result["total_errors"] += 1
                return result

        for idx, op in enumerate(ops):
            try:
                payload = self.build_payload(op, app_id or "<dry-run>", vertical_name, tags)
                name = payload["data"]["attributes"]["name"]
                if dry_run:
                    logger.info(f"[DRY RUN] Would create RUM operation '{name}'")
                    result["created_names"].append(name)
                    result["total_created"] += 1
                    continue
                resp = api_client._request("POST", OPERATIONS_ENDPOINT, json_data=payload)
                op_id = (resp.get("data") or {}).get("id")
                if not op_id:
                    raise RuntimeError("no operation id in response")
                result["created_ids"].append(op_id)
                result["created_names"].append(name)
                result["total_created"] += 1
                logger.info(f"Created RUM operation '{name}' ({op_id})")
            except Exception as e:
                msg = f"Error deploying RUM operation {idx}: {e}"
                result["errors"].append(msg)
                result["total_errors"] += 1
                logger.error(msg)
        return result

    def build_payload(
        self,
        config: Dict[str, Any],
        application_id: str,
        vertical_name: str,
        additional_tags: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        for field in ("name", "start", "success", "failure"):
            if field not in config:
                raise KeyError(f"Required field '{field}' missing")

        def step(key: str) -> Dict[str, str]:
            s = config[key]
            return {
                "query": f"@application.id:{application_id} {s['query']} @type:{s['event_type']}",
                "event_type": s["event_type"],
            }

        tags: List[str] = list(config.get("tags", []))
        tags += [f"vertical:{vertical_name}", "dd-demo-toolkit:true", f"team:dd-demo-{vertical_name}"]
        for key, value in (additional_tags or {}).items():
            tags.append(f"{key}:{value}")

        attrs: Dict[str, Any] = {
            "name": config["name"],
            "display_name": config.get("display_name", config["name"]),
            "description": config.get("description", ""),
            "category": config.get("category", "custom"),
            "application_id": application_id,
            "start": step("start"),
            "success": step("success"),
            "failure": step("failure"),
            "abandonment": bool(config.get("abandonment", False)),
            "tags": list(dict.fromkeys(tags)),
        }
        return {"data": {"type": "operations", "attributes": attrs}}

    def _resolve_app_id(self, vertical_path: Path, api_client: DatadogAPIClient) -> str:
        env_id = os.getenv("DD_RUM_APPLICATION_ID")
        if env_id:
            return env_id
        app_name = None
        try:
            cfg = yaml.safe_load((vertical_path / "config.yaml").read_text()) or {}
            app_name = (cfg.get("rum") or {}).get("app_name")
        except (yaml.YAMLError, IOError):
            pass
        if app_name:
            for app in api_client._request("GET", APPLICATIONS_ENDPOINT).get("data", []):
                attrs = app.get("attributes", {})
                if attrs.get("name") == app_name:
                    return attrs.get("application_id") or app["id"]
        raise RuntimeError(
            "No RUM application id: set DD_RUM_APPLICATION_ID or create the "
            f"'{app_name or 'rum.app_name'}' RUM application first"
        )

    def _list_toolkit_ops(self, api_client: DatadogAPIClient, vertical_name: Optional[str]) -> List[Dict[str, Any]]:
        # Listing is GET /operations/search (paged): a bare GET on /operations is a
        # 404, so teardown used to find nothing and every Deploy left them behind.
        ops: List[Dict[str, Any]] = []
        offset = 0
        while True:
            page = api_client._request("GET", f"{OPERATIONS_ENDPOINT}/search",
                                       params={"page[limit]": 100, "page[offset]": offset}).get("data", [])
            ops += page
            if len(page) < 100:
                break
            offset += 100
        want = "dd-demo-toolkit:true" if vertical_name is None else f"vertical:{vertical_name}"
        return [o for o in ops if want in o.get("attributes", {}).get("tags", [])]

    def teardown(
        self,
        api_client: DatadogAPIClient,
        vertical_name: Optional[str],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        result = {"deleted_ids": [], "deleted_names": [], "errors": [], "total_deleted": 0, "total_errors": 0}
        try:
            targets = self._list_toolkit_ops(api_client, vertical_name)
        except RuntimeError as e:
            result["errors"].append(f"Failed to list RUM operations: {e}")
            result["total_errors"] += 1
            return result
        for op in targets:
            op_id, name = op.get("id"), op.get("attributes", {}).get("name", "")
            try:
                if not dry_run:
                    api_client._request("DELETE", f"{OPERATIONS_ENDPOINT}/{op_id}")
                result["deleted_ids"].append(op_id)
                result["deleted_names"].append(name)
                result["total_deleted"] += 1
            except RuntimeError as e:
                result["errors"].append(f"Failed to delete RUM operation {op_id}: {e}")
                result["total_errors"] += 1
        return result

    def list_deployed(self, api_client: DatadogAPIClient, vertical_name: str) -> Dict[str, Any]:
        result = {"rum_operations": [], "total": 0, "error": None}
        try:
            result["rum_operations"] = self._list_toolkit_ops(api_client, vertical_name)
        except RuntimeError as e:
            result["error"] = f"Failed to list RUM operations: {e}"
            return result
        result["total"] = len(result["rum_operations"])
        return result
