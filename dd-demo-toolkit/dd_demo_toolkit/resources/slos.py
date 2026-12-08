"""
SLO resource manager for dd-demo-toolkit.

Handles deployment, deletion, and listing of Datadog SLOs for verticals.
"""

import copy
import logging
from pathlib import Path
from string import Template
from typing import Dict, List, Any, Optional

import yaml

from dd_demo_toolkit.utils.dd_api import DatadogAPIClient


logger = logging.getLogger(__name__)

_SLO_PAGE_SIZE = 1000


def expand_slos(config: Any) -> List[Any]:
    """
    Expand an ``slos.yaml`` document into the flat list of SLO definitions.

    Besides a bare list or ``{slos: [...]}``, the file may carry
    ``matrices:``, named lists of rows. An SLO with ``for_each: <matrix>`` is
    emitted once per row, with ``${key}`` replaced by the row's values in every
    string. This is how one definition becomes one SLO per brand, so each brand
    gets its own budget, alert and ``brand:`` tag. Other top-level keys (YAML
    anchors for shared blocks, say) are ignored.

    Raises:
        KeyError: If ``for_each`` names a matrix that doesn't exist.
    """
    if not config:
        return []
    if isinstance(config, list):
        return config
    slos = config.get("slos") or []
    matrices = config.get("matrices") or {}

    expanded: List[Any] = []
    for slo in slos:
        if not isinstance(slo, dict):
            expanded.append(slo)
            continue
        axis = slo.get("for_each")
        if axis is None:
            expanded.append(slo)
            continue
        template = {k: v for k, v in slo.items() if k != "for_each"}
        rows = matrices.get(axis)
        if not rows:
            raise KeyError(f"for_each '{axis}' names no matrix in slos.yaml")
        for row in rows:
            values = {k: str(v) for k, v in row.items()}
            expanded.append(_substitute(copy.deepcopy(template), values))
    return expanded


def _substitute(value: Any, values: Dict[str, str]) -> Any:
    if isinstance(value, str):
        return Template(value).safe_substitute(values)
    if isinstance(value, list):
        return [_substitute(v, values) for v in value]
    if isinstance(value, dict):
        return {k: _substitute(v, values) for k, v in value.items()}
    return value


def list_all_slos(api_client: DatadogAPIClient) -> List[Dict[str, Any]]:
    """Every SLO in the org. ``GET /api/v1/slo`` pages by ``limit``/``offset``."""
    slos: List[Dict[str, Any]] = []
    offset = 0
    while True:
        page = api_client._request(
            "GET", "/api/v1/slo", params={"limit": _SLO_PAGE_SIZE, "offset": offset}
        ).get("data", []) or []
        slos.extend(page)
        if len(page) < _SLO_PAGE_SIZE:
            return slos
        offset += _SLO_PAGE_SIZE


class SLOManager:
    """Manages deployment and lifecycle of Datadog SLOs."""

    def __init__(self) -> None:
        """Initialize the SLO manager."""
        pass

    def deploy(
        self,
        vertical_path: str,
        api_client: DatadogAPIClient,
        tags: Optional[Dict[str, str]] = None,
        dry_run: bool = False,
        vertical_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Deploy SLOs from a vertical.

        Reads slos.yaml from the vertical path and creates SLOs via API.
        Each SLO definition should include: name, type, thresholds, description, etc.

        Args:
            vertical_path: Path to the vertical directory.
            api_client: Datadog API client instance.
            tags: Additional tags to inject (vertical and dd-demo-toolkit tags added automatically).
            dry_run: If True, skip API calls and return what would be created.

        Returns:
            Dictionary with keys:
            - created_ids: List of created SLO IDs
            - created_names: List of created SLO names
            - errors: List of error messages
            - total_created: Number of successfully created SLOs
            - total_errors: Number of failed deployments
        """
        vertical_path_obj = Path(vertical_path)
        slos_file = vertical_path_obj / "slos.yaml"

        result = {
            "created_ids": [],
            "created_names": [],
            "alert_ids": [],
            "errors": [],
            "total_created": 0,
            "total_errors": 0,
        }

        if not slos_file.exists():
            logger.info(f"No slos.yaml file found at {slos_file}")
            return result

        if vertical_name is None:
            vertical_name = vertical_path_obj.name

        try:
            with open(slos_file, "r") as f:
                config = yaml.safe_load(f)
        except yaml.YAMLError as e:
            error_msg = f"Failed to parse slos.yaml: {str(e)}"
            result["errors"].append(error_msg)
            result["total_errors"] += 1
            logger.error(error_msg)
            return result
        except IOError as e:
            error_msg = f"Failed to read slos.yaml: {str(e)}"
            result["errors"].append(error_msg)
            result["total_errors"] += 1
            logger.error(error_msg)
            return result

        if not config:
            logger.info("No SLOs defined in slos.yaml")
            return result

        try:
            slos = expand_slos(config)
        except KeyError as e:
            result["errors"].append(str(e))
            result["total_errors"] += 1
            logger.error(str(e))
            return result
        if not slos:
            logger.info("No SLOs found in slos.yaml")
            return result

        logger.info(f"Deploying {len(slos)} SLO(s) for vertical '{vertical_name}'")

        for idx, slo_config in enumerate(slos):
            try:
                # Build the SLO payload
                payload = self._build_slo_payload(slo_config, vertical_name, tags)

                if dry_run:
                    slo_name = payload.get("name", f"slo-{idx}")
                    logger.info(f"[DRY RUN] Would create SLO '{slo_name}'")
                    if slo_config.get("burn_rate_alert"):
                        logger.info(f"[DRY RUN] Would create burn-rate alert for '{slo_name}'")
                    result["created_names"].append(slo_name)
                    result["total_created"] += 1
                else:
                    # Create via API
                    response = api_client.create_slo(payload)
                    # SLO API returns {"data": [{"id": ..., "name": ...}]}
                    slo_data = response.get("data", [response])
                    if isinstance(slo_data, list) and slo_data:
                        slo_data = slo_data[0]
                    elif isinstance(slo_data, dict):
                        pass
                    else:
                        slo_data = response
                    slo_id = slo_data.get("id")
                    slo_name = slo_data.get("name", "")

                    if slo_id:
                        result["created_ids"].append(slo_id)
                        result["created_names"].append(slo_name)
                        result["total_created"] += 1
                        logger.info(f"Created SLO '{slo_name}' with ID {slo_id}")
                        if slo_config.get("burn_rate_alert"):
                            self._create_burn_rate_alert(
                                api_client, slo_id, payload, slo_config["burn_rate_alert"], result
                            )
                    else:
                        error_msg = f"No SLO ID in response for SLO {idx}"
                        result["errors"].append(error_msg)
                        result["total_errors"] += 1
                        logger.error(error_msg)

            except KeyError as e:
                error_msg = f"SLO {idx} missing required field: {str(e)}"
                result["errors"].append(error_msg)
                result["total_errors"] += 1
                logger.error(error_msg)
            except RuntimeError as e:
                error_msg = f"API error deploying SLO {idx}: {str(e)}"
                result["errors"].append(error_msg)
                result["total_errors"] += 1
                logger.error(error_msg)
            except Exception as e:
                error_msg = f"Unexpected error deploying SLO {idx}: {str(e)}"
                result["errors"].append(error_msg)
                result["total_errors"] += 1
                logger.error(error_msg)

        logger.info(
            f"SLO deployment complete: {result['total_created']} created, "
            f"{result['total_errors']} errors"
        )

        return result

    def _build_slo_payload(
        self,
        config: Dict[str, Any],
        vertical_name: str,
        additional_tags: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """
        Build an SLO payload from config.

        Args:
            config: SLO configuration dict.
            vertical_name: Vertical name for tagging.
            additional_tags: Additional tags to add.

        Returns:
            SLO payload ready for API submission.

        Raises:
            KeyError: If required fields are missing.
        """
        # Validate required fields
        required = ["name", "type"]
        for field in required:
            if field not in config:
                raise KeyError(f"Required field '{field}' missing")

        payload = {
            "name": config["name"],
            "type": config["type"],
        }

        # Add optional fields if present
        if "description" in config:
            payload["description"] = config["description"]
        if "groups" in config:
            payload["groups"] = config["groups"]
        if "query" in config:
            payload["query"] = config["query"]
        if "time_slice" in config:
            payload["sli_specification"] = {
                "time_slice": self._time_slice_condition(config["time_slice"])
            }

        # Build thresholds array — the SLO API requires this format:
        # "thresholds": [{"target": 99.9, "timeframe": "30d"}]
        if "thresholds" in config:
            # Already in correct format
            payload["thresholds"] = config["thresholds"]
        elif "target" in config:
            # Convert flat target/timeframe to thresholds array
            threshold = {"target": config["target"]}
            if "timeframe" in config:
                threshold["timeframe"] = config["timeframe"]
            else:
                threshold["timeframe"] = "30d"
            if "target_display" in config:
                threshold["target_display"] = config["target_display"]
            if "warning" in config:
                threshold["warning"] = config["warning"]
            payload["thresholds"] = [threshold]

        # Add tags
        tags = config.get("tags", []) if isinstance(config.get("tags"), list) else []
        tags.append(f"vertical:{vertical_name}")
        tags.append("dd-demo-toolkit:true")
        tags.append(f"team:dd-demo-{vertical_name}")

        if additional_tags:
            for key, value in additional_tags.items():
                tags.append(f"{key}:{value}")

        payload["tags"] = list(dict.fromkeys(tags))

        return payload

    @staticmethod
    def _time_slice_condition(spec: Dict[str, Any]) -> Dict[str, Any]:
        """
        Build the time-slice SLI from YAML.

        ``query`` (one metric query, named ``query1``) or ``queries``
        (``{name: query}``), an optional ``formula`` (default: the first query
        name), ``comparator``, ``threshold`` and ``query_interval_seconds``
        (60 or 300; default 300). Arithmetic such as a ns→ms conversion goes in
        the formula, not the query string.
        """
        queries = spec.get("queries") or {"query1": spec["query"]}
        return {
            "comparator": spec["comparator"],
            "threshold": spec["threshold"],
            "query_interval_seconds": spec.get("query_interval_seconds", 300),
            "query": {
                "formulas": [{"formula": spec.get("formula", next(iter(queries)))}],
                "queries": [
                    {"data_source": "metrics", "name": name, "query": query}
                    for name, query in queries.items()
                ],
            },
        }

    def _create_burn_rate_alert(
        self,
        api_client: DatadogAPIClient,
        slo_id: str,
        slo_payload: Dict[str, Any],
        alert: Dict[str, Any],
        result: Dict[str, Any],
    ) -> None:
        """
        Create the SLO's aligned monitor: a multi-window burn-rate alert.

        It carries the SLO's tags (``vertical:``, ``dd-demo-toolkit:true``), so
        the monitor teardown removes it, and SLO teardown removes any it finds
        before the SLOs, so no alert is left on a deleted SLO. A failure is an
        error for the run but leaves the SLO in place.
        """
        try:
            payload = self._build_burn_rate_payload(slo_id, slo_payload, alert)
            response = api_client.create_monitor(payload)
            result["alert_ids"].append(response.get("id"))
            logger.info(f"Created burn-rate alert {response.get('id')} for SLO {slo_id}")
        except (KeyError, RuntimeError) as e:
            error_msg = f"Burn-rate alert for SLO '{slo_payload['name']}' failed: {str(e)}"
            result["errors"].append(error_msg)
            result["total_errors"] += 1
            logger.error(error_msg)

    @staticmethod
    def _build_burn_rate_payload(
        slo_id: str, slo_payload: Dict[str, Any], alert: Dict[str, Any]
    ) -> Dict[str, Any]:
        timeframe = slo_payload["thresholds"][0]["timeframe"]
        threshold = alert.get("threshold", 14.4)
        names = {"slo_name": slo_payload["name"]}
        query = (
            f'burn_rate("{slo_id}").over("{timeframe}")'
            f'.long_window("{alert.get("long_window", "1h")}")'
            f'.short_window("{alert.get("short_window", "5m")}") > {threshold}'
        )
        thresholds = {"critical": threshold}
        if "warning" in alert:
            thresholds["warning"] = alert["warning"]
        default_message = (
            f"{slo_payload['name']} is spending its {timeframe} error budget "
            f"{threshold}x faster than it can sustain, over both the long and short window."
        )
        return {
            "name": Template(alert.get("name", "${slo_name}: burn rate")).safe_substitute(names),
            "type": "slo alert",
            "query": query,
            "message": Template(alert.get("message", default_message)).safe_substitute(names),
            "tags": list(slo_payload["tags"]),
            "priority": alert.get("priority", 4),
            "options": {"thresholds": thresholds, "notify_no_data": False},
        }

    def teardown(
        self,
        api_client: DatadogAPIClient,
        vertical_name: Optional[str],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """
        Delete SLOs tagged by the toolkit.

        Args:
            api_client: Datadog API client instance.
            vertical_name: Name of the vertical to clean up. If ``None``, every
                SLO tagged ``dd-demo-toolkit:true`` is deleted regardless of
                vertical (orphan-sweep mode).
            dry_run: If True, skip API calls and return what would be deleted.

        Returns:
            Dictionary with keys:
            - deleted_ids: List of deleted SLO IDs
            - deleted_names: List of deleted SLO names
            - errors: List of error messages
            - total_deleted: Number of successfully deleted SLOs
            - total_errors: Number of failed deletions
        """
        result = {
            "deleted_ids": [],
            "deleted_names": [],
            "deleted_alert_ids": [],
            "errors": [],
            "total_deleted": 0,
            "total_errors": 0,
        }

        self._teardown_burn_rate_alerts(api_client, vertical_name, dry_run, result)

        try:
            slo_list = list_all_slos(api_client)
        except RuntimeError as e:
            error_msg = f"Failed to list SLOs: {str(e)}"
            result["errors"].append(error_msg)
            result["total_errors"] += 1
            logger.error(error_msg)
            return result

        # Filter by vertical tag, or by toolkit marker when no vertical given.
        if vertical_name is None:
            slos_to_delete = [
                s for s in slo_list
                if "dd-demo-toolkit:true" in s.get("tags", [])
            ]
            scope_label = "all toolkit-managed verticals"
        else:
            target_tag = f"vertical:{vertical_name}"
            slos_to_delete = [
                s for s in slo_list
                if target_tag in s.get("tags", [])
            ]
            scope_label = f"vertical '{vertical_name}'"

        logger.info(
            f"Found {len(slos_to_delete)} SLO(s) to delete for {scope_label}"
        )

        for slo in slos_to_delete:
            slo_id = slo.get("id")
            slo_name = slo.get("name", "")

            try:
                if dry_run:
                    logger.info(f"[DRY RUN] Would delete SLO {slo_id}")
                    result["deleted_ids"].append(slo_id)
                    result["deleted_names"].append(slo_name)
                    result["total_deleted"] += 1
                else:
                    api_client.delete_slo(slo_id)
                    result["deleted_ids"].append(slo_id)
                    result["deleted_names"].append(slo_name)
                    result["total_deleted"] += 1
                    logger.info(f"Deleted SLO {slo_id} ({slo_name})")
            except RuntimeError as e:
                error_msg = f"Failed to delete SLO {slo_id}: {str(e)}"
                result["errors"].append(error_msg)
                result["total_errors"] += 1
                logger.error(error_msg)

        logger.info(
            f"SLO teardown complete: {result['total_deleted']} deleted, "
            f"{result['total_errors']} errors"
        )

        return result

    def _teardown_burn_rate_alerts(
        self,
        api_client: DatadogAPIClient,
        vertical_name: Optional[str],
        dry_run: bool,
        result: Dict[str, Any],
    ) -> None:
        """Delete the toolkit's SLO alerts before their SLOs, so none points at a deleted SLO."""
        marker = "dd-demo-toolkit:true" if vertical_name is None else f"vertical:{vertical_name}"
        try:
            monitors = api_client.list_monitors().get("monitors", [])
        except RuntimeError as e:
            error_msg = f"Failed to list SLO alerts: {str(e)}"
            result["errors"].append(error_msg)
            result["total_errors"] += 1
            logger.error(error_msg)
            return
        for monitor in monitors:
            if monitor.get("type") != "slo alert" or marker not in (monitor.get("tags") or []):
                continue
            try:
                if not dry_run:
                    api_client.delete_monitor(monitor["id"])
                result["deleted_alert_ids"].append(monitor["id"])
            except RuntimeError as e:
                error_msg = f"Failed to delete SLO alert {monitor['id']}: {str(e)}"
                result["errors"].append(error_msg)
                result["total_errors"] += 1
                logger.error(error_msg)

    def list_deployed(
        self,
        api_client: DatadogAPIClient,
        vertical_name: str,
    ) -> Dict[str, Any]:
        """
        List all SLOs deployed for a vertical.

        Args:
            api_client: Datadog API client instance.
            vertical_name: Name of the vertical.

        Returns:
            Dictionary with keys:
            - slos: List of SLO objects
            - total: Count of SLOs
            - error: Error message if listing failed, None otherwise
        """
        result = {
            "slos": [],
            "total": 0,
            "error": None,
        }

        try:
            slo_list = list_all_slos(api_client)
        except RuntimeError as e:
            result["error"] = f"Failed to list SLOs: {str(e)}"
            logger.error(result["error"])
            return result

        target_tag = f"vertical:{vertical_name}"
        deployed = [
            s for s in slo_list
            if target_tag in s.get("tags", [])
        ]

        result["slos"] = deployed
        result["total"] = len(deployed)
        logger.info(f"Found {result['total']} SLO(s) for vertical '{vertical_name}'")

        return result
