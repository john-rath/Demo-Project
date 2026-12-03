"""
Datadog API client wrapper for creating and managing dashboards, monitors, notebooks, and SLOs.
"""

import logging
import os
import random
import time
from typing import Optional, Dict, Any, List
import requests
from dotenv import load_dotenv


logger = logging.getLogger(__name__)

# Retry policy for transient Datadog API failures.
# 429 (rate-limit) and 5xx (server error) are retried; other 4xx are
# deterministic and won't improve with retries.
_RETRY_STATUS_CODES = {429, 500, 502, 503, 504}
_RETRY_MAX_ATTEMPTS = 6
_RETRY_BACKOFF_BASE_SEC = 1.5
_RETRY_BACKOFF_MAX_SEC = 60.0

# GET requests that list large result sets (notebooks, dashboards) take
# longer than simple POSTs — give them more time before timing out.
_TIMEOUT_GET_SEC = 30
_TIMEOUT_WRITE_SEC = 10


def _jittered_backoff(attempt: int, base: float = _RETRY_BACKOFF_BASE_SEC) -> float:
    """Full-jitter exponential backoff capped at _RETRY_BACKOFF_MAX_SEC.

    Spreads retries across concurrent callers to avoid thundering herd
    against the Datadog rate limiter.
    """
    cap = min(_RETRY_BACKOFF_MAX_SEC, base * (2 ** attempt))
    return random.uniform(0, cap)


class DatadogAPIClient:
    """
    Wrapper around Datadog REST API with support for multiple sites.

    Reads credentials from environment variables or .env file:
    - DD_API_KEY: Datadog API key
    - DD_APP_KEY: Datadog application key
    - DD_SITE: Datadog site (e.g., datadoghq.com, us3.datadoghq.com, etc.)
    """

    # Mapping of site domains to API base URLs
    SITE_MAPPING = {
        "datadoghq.com": "https://api.datadoghq.com",
        "us3.datadoghq.com": "https://api.us3.datadoghq.com",
        "us5.datadoghq.com": "https://api.us5.datadoghq.com",
        "datadoghq.eu": "https://api.datadoghq.eu",
        "ap1.datadoghq.com": "https://api.ap1.datadoghq.com",
        "ddog-gov.com": "https://api.ddog-gov.com",
    }

    def __init__(self, api_key: Optional[str] = None, app_key: Optional[str] = None,
                 site: Optional[str] = None):
        """
        Initialize the Datadog API client.

        Args:
            api_key: Datadog API key. If None, reads from DD_API_KEY env var.
            app_key: Datadog application key. If None, reads from DD_APP_KEY env var.
            site: Datadog site domain. If None, reads from DD_SITE env var. Defaults to datadoghq.com.

        Raises:
            ValueError: If required credentials are missing.
        """
        self.api_key = api_key or os.getenv("DD_API_KEY")
        self.app_key = app_key or os.getenv("DD_APP_KEY")
        self.site = site or os.getenv("DD_SITE", "datadoghq.com")

        if not self.api_key:
            raise ValueError("DD_API_KEY not provided and not found in environment")
        if not self.app_key:
            raise ValueError("DD_APP_KEY not provided and not found in environment")

        # Resolve site to base URL
        if self.site not in self.SITE_MAPPING:
            raise ValueError(f"Unknown DD_SITE: {self.site}. Supported sites: {list(self.SITE_MAPPING.keys())}")

        self.base_url = self.SITE_MAPPING[self.site]

        # Common headers
        self.headers = {
            "DD-API-KEY": self.api_key,
            "DD-APPLICATION-KEY": self.app_key,
            "Content-Type": "application/json",
        }

    @classmethod
    def load_env(cls, path: str = ".env") -> "DatadogAPIClient":
        """
        Load environment variables from a .env file and create a client.

        Args:
            path: Path to .env file. Defaults to ".env".

        Returns:
            DatadogAPIClient instance.

        Raises:
            ValueError: If required credentials are missing after loading .env.
        """
        load_dotenv(path)
        return cls()

    def _request(self, method: str, endpoint: str, json_data: Optional[Dict[str, Any]] = None,
                 params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """
        Make a request to the Datadog API.

        Args:
            method: HTTP method (GET, POST, DELETE, etc.).
            endpoint: API endpoint (e.g., "/api/v1/dashboard").
            json_data: JSON payload for POST/PUT requests.
            params: Query parameters.

        Returns:
            Parsed JSON response.

        Raises:
            RuntimeError: If the request fails.
        """
        url = f"{self.base_url}{endpoint}"
        method_upper = method.upper()
        timeout = _TIMEOUT_GET_SEC if method_upper == "GET" else _TIMEOUT_WRITE_SEC

        for attempt in range(1, _RETRY_MAX_ATTEMPTS + 1):
            try:
                if method_upper == "GET":
                    response = requests.get(url, headers=self.headers, params=params, timeout=timeout)
                elif method_upper == "POST":
                    response = requests.post(url, headers=self.headers, json=json_data, params=params, timeout=timeout)
                elif method_upper == "PUT":
                    response = requests.put(url, headers=self.headers, json=json_data, params=params, timeout=timeout)
                elif method_upper == "PATCH":
                    response = requests.patch(url, headers=self.headers, json=json_data, params=params, timeout=timeout)
                elif method_upper == "DELETE":
                    response = requests.delete(url, headers=self.headers, json=json_data, params=params, timeout=timeout)
                else:
                    raise ValueError(f"Unsupported HTTP method: {method}")

                response.raise_for_status()
                return response.json() if response.text else {}

            except requests.exceptions.HTTPError as e:
                status = e.response.status_code if e.response is not None else None
                if status in _RETRY_STATUS_CODES and attempt < _RETRY_MAX_ATTEMPTS:
                    if status == 429:
                        # Respect Retry-After if the server sends it; otherwise
                        # use jittered backoff with a longer base for rate limits.
                        retry_after = None
                        if e.response is not None:
                            try:
                                retry_after = float(e.response.headers.get("Retry-After", ""))
                            except (ValueError, TypeError):
                                pass
                        wait = retry_after if retry_after is not None else _jittered_backoff(attempt, base=5.0)
                        logger.warning(
                            "Datadog API %s %s rate-limited (429), retrying in %.1fs "
                            "(attempt %d/%d)",
                            method_upper, endpoint, wait, attempt, _RETRY_MAX_ATTEMPTS,
                        )
                    else:
                        wait = _jittered_backoff(attempt)
                        logger.warning(
                            "Datadog API %s %s returned %d, retrying in %.1fs "
                            "(attempt %d/%d)",
                            method_upper, endpoint, status, wait,
                            attempt, _RETRY_MAX_ATTEMPTS,
                        )
                    time.sleep(wait)
                    continue
                # Final attempt or non-retriable status: surface the failure.
                body = ""
                if e.response is not None:
                    try:
                        body = e.response.text[:1000]
                    except Exception:
                        pass
                raise RuntimeError(
                    f"Datadog API request failed ({method} {endpoint}): "
                    f"{status if status is not None else 'N/A'} - {body or str(e)}"
                )
            except (requests.exceptions.ConnectionError,
                    requests.exceptions.Timeout) as e:
                if attempt < _RETRY_MAX_ATTEMPTS:
                    wait = _jittered_backoff(attempt)
                    logger.warning(
                        "Datadog API %s %s network error (%s), retrying in %.1fs "
                        "(attempt %d/%d)",
                        method_upper, endpoint, type(e).__name__, wait,
                        attempt, _RETRY_MAX_ATTEMPTS,
                    )
                    time.sleep(wait)
                    continue
                raise RuntimeError(f"Datadog API request failed ({method} {endpoint}): {str(e)}")
            except requests.exceptions.RequestException as e:
                raise RuntimeError(f"Datadog API request failed ({method} {endpoint}): {str(e)}")

    def create_dashboard(self, json_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a new dashboard.

        Args:
            json_payload: Dashboard configuration JSON.

        Returns:
            API response with created dashboard details.
        """
        return self._request("POST", "/api/v1/dashboard", json_data=json_payload)

    def delete_dashboard(self, dashboard_id: str) -> Dict[str, Any]:
        """
        Delete a dashboard by ID.

        Args:
            dashboard_id: ID of the dashboard to delete.

        Returns:
            API response.
        """
        return self._request("DELETE", f"/api/v1/dashboard/{dashboard_id}")

    def list_dashboards(self) -> Dict[str, Any]:
        """
        List all dashboards, paging through every result.

        The Datadog /api/v1/dashboard endpoint paginates with ``start`` (offset)
        and ``count`` (page size, max 100). Without pagination the teardown
        step only sees the first page, which causes older toolkit-managed
        dashboards to survive across demo runs.

        Returns:
            API response shaped like a single page ({"dashboards": [...]}) but
            with the full result set concatenated across all pages.
        """
        page_size = 100
        start = 0
        all_dashboards: List[Dict[str, Any]] = []
        last_response: Dict[str, Any] = {}

        while True:
            params = {"start": start, "count": page_size}
            response = self._request("GET", "/api/v1/dashboard", params=params)
            last_response = response
            page = response.get("dashboards", []) or []
            all_dashboards.extend(page)
            if len(page) < page_size:
                break
            start += page_size

        # Preserve the envelope of the last page for callers that read other
        # top-level fields, but replace the list with the fully-paged result.
        result = dict(last_response)
        result["dashboards"] = all_dashboards
        return result

    # --- Dashboard lists (manual/custom) --------------------------------
    # Datadog has no API to "favorite"/star a dashboard (that is a per-user UI
    # preference; `is_favorite` is read-only). A manual dashboard list is the
    # supported, shared equivalent — it groups the toolkit's dashboards under
    # one entry in the left nav for every user. See DashboardManager.

    def create_dashboard_list(self, name: str) -> Dict[str, Any]:
        """
        Create a manual (custom) dashboard list.

        Args:
            name: Display name of the list.

        Returns:
            API response including the new list's ``id``.
        """
        return self._request(
            "POST", "/api/v1/dashboard/lists/manual", json_data={"name": name}
        )

    def list_dashboard_lists(self) -> Dict[str, Any]:
        """
        List manual dashboard lists.

        Returns:
            API response shaped like ``{"dashboard_lists": [{"id", "name", ...}]}``.
        """
        return self._request("GET", "/api/v1/dashboard/lists/manual")

    def add_dashboards_to_list(
        self, list_id: Any, items: List[Dict[str, str]]
    ) -> Dict[str, Any]:
        """
        Add dashboards to a manual list (v2 endpoint).

        Args:
            list_id: ID of the manual dashboard list.
            items: List of ``{"id": <dashboard_id>, "type": <dashboard_type>}``
                where type is a Datadog dashboard type enum value
                (e.g. ``custom_timeboard`` for ordered dashboards,
                ``custom_screenboard`` for free-layout).

        Returns:
            API response listing the dashboards added.
        """
        payload = {
            "dashboards": [
                {"type": item["type"], "id": str(item["id"])} for item in items
            ]
        }
        return self._request(
            "POST",
            f"/api/v2/dashboard/lists/manual/{list_id}/dashboards",
            json_data=payload,
        )

    def delete_dashboard_list(self, list_id: Any) -> Dict[str, Any]:
        """
        Delete a manual dashboard list by ID (does not delete its dashboards).

        Args:
            list_id: ID of the manual dashboard list.

        Returns:
            API response.
        """
        return self._request(
            "DELETE", f"/api/v1/dashboard/lists/manual/{list_id}"
        )

    def create_monitor(self, json_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a new monitor.

        Args:
            json_payload: Monitor configuration JSON.

        Returns:
            API response with created monitor details.
        """
        return self._request("POST", "/api/v1/monitor", json_data=json_payload)

    def delete_monitor(self, monitor_id: int) -> Dict[str, Any]:
        """
        Delete a monitor by ID.

        Args:
            monitor_id: ID of the monitor to delete.

        Returns:
            API response.
        """
        return self._request("DELETE", f"/api/v1/monitor/{monitor_id}")

    def list_monitors(self, tag: Optional[str] = None) -> Dict[str, Any]:
        """
        List monitors, paging through every result.

        The Datadog /api/v1/monitor endpoint paginates with ``page`` (0-indexed)
        and ``page_size`` (default 100, max 1000). Without pagination, teardown
        only sees the first page, so monitors beyond page 1 survive across
        demo runs and accumulate indefinitely.

        Args:
            tag: Optional tag filter. Passed as ``monitor_tags`` (comma-
                separated tag expression) per Datadog's list-monitor API.
                NOTE: the previous implementation incorrectly used the
                ``name`` parameter for this, which filters by monitor name
                rather than by tag.

        Returns:
            API response shaped as a single page ({"monitors": [...]}) but with
            the full result set concatenated across all pages.
        """
        page_size = 1000  # Datadog max
        page = 0
        all_monitors: List[Dict[str, Any]] = []

        while True:
            params: Dict[str, Any] = {
                "page": page,
                "page_size": page_size,
            }
            if tag:
                params["monitor_tags"] = tag
            response = self._request("GET", "/api/v1/monitor", params=params)

            # /api/v1/monitor historically returns a bare JSON array. Be
            # defensive and accept either shape.
            if isinstance(response, list):
                page_items = response
            else:
                page_items = response.get("monitors", []) or []

            all_monitors.extend(page_items)
            if len(page_items) < page_size:
                break
            page += 1

        # Return the full list in the "monitors" envelope. MonitorManager
        # handles both the list and dict shapes, so this is compatible with
        # both of the historical response formats.
        return {"monitors": all_monitors}

    def create_notebook(self, json_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a new notebook.

        Args:
            json_payload: Notebook configuration JSON.

        Returns:
            API response with created notebook details.
        """
        return self._request("POST", "/api/v1/notebooks", json_data=json_payload)

    def get_notebook(self, notebook_id: int) -> Dict[str, Any]:
        """Fetch a single notebook by ID."""
        return self._request("GET", f"/api/v1/notebooks/{notebook_id}")

    def update_notebook(self, notebook_id: int, json_payload: Dict[str, Any]) -> Dict[str, Any]:
        """Replace a notebook (full PUT)."""
        return self._request("PUT", f"/api/v1/notebooks/{notebook_id}", json_data=json_payload)

    def delete_notebook(self, notebook_id: int) -> Dict[str, Any]:
        """
        Delete a notebook by ID.

        Args:
            notebook_id: ID of the notebook to delete.

        Returns:
            API response.
        """
        return self._request("DELETE", f"/api/v1/notebooks/{notebook_id}")

    def list_notebooks(self) -> Dict[str, Any]:
        """
        List all notebooks, paging through every result.

        The Datadog /api/v1/notebooks endpoint paginates with ``start`` (offset)
        and ``count`` (max 100). Without pagination the teardown step sees only
        the first 100 notebooks, which is why older toolkit-managed notebooks
        linger across demo runs.

        Returns:
            API response shaped like a single page ({"data": [...]}) but with
            the full result set concatenated across all pages.
        """
        page_size = 100  # Datadog max for notebooks
        start = 0
        all_notebooks: List[Dict[str, Any]] = []
        last_response: Dict[str, Any] = {}

        while True:
            params = {"start": start, "count": page_size}
            response = self._request("GET", "/api/v1/notebooks", params=params)
            last_response = response
            page = response.get("data", []) or []
            all_notebooks.extend(page)
            if len(page) < page_size:
                break
            start += page_size

        # Preserve meta/links from the last page but swap in the fully-paged
        # data array.
        result = dict(last_response)
        result["data"] = all_notebooks
        return result

    def create_slo(self, json_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a new SLO (Service Level Objective).

        Args:
            json_payload: SLO configuration JSON.

        Returns:
            API response with created SLO details.
        """
        return self._request("POST", "/api/v1/slo", json_data=json_payload)

    def delete_slo(self, slo_id: str) -> Dict[str, Any]:
        """
        Delete an SLO by ID.

        Args:
            slo_id: ID of the SLO to delete.

        Returns:
            API response.
        """
        return self._request("DELETE", f"/api/v1/slo/{slo_id}")

    def register_service(self, json_payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Register a service in the Datadog catalog (Service Definition API v2).

        Args:
            json_payload: Service definition as a dict (JSON payload).

        Returns:
            API response.

        Note:
            Uses the v2 service definitions endpoint with JSON content type.
        """
        return self._request("POST", "/api/v2/services/definitions", json_data=json_payload)

    # ===== Workflow Automation API =====

    def create_workflow(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a new workflow via Datadog Workflow Automation API.

        Args:
            payload: Workflow payload containing data.attributes.name, description, trigger, steps, tags, etc.

        Returns:
            API response with created workflow details.
        """
        return self._request("POST", "/api/v2/workflows", json_data=payload)

    def delete_workflow(self, workflow_id: str) -> Dict[str, Any]:
        """
        Delete a workflow by ID.

        Args:
            workflow_id: ID of the workflow to delete.

        Returns:
            API response.
        """
        return self._request("DELETE", f"/api/v2/workflows/{workflow_id}")

    def list_workflows(self, tag_filter: Optional[str] = None) -> Dict[str, Any]:
        """
        List all workflows, optionally filtered by tag.

        Args:
            tag_filter: Optional tag filter (e.g., "vertical:healthcare").

        Returns:
            API response with workflows list.
        """
        params = {}
        if tag_filter:
            params["filter[tags]"] = tag_filter
        return self._request("GET", "/api/v2/workflows", params=params)

    # ===== Incident Management API =====

    def create_incident(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a new incident via Datadog Incident Management API.

        Args:
            payload: Incident payload with data.attributes (title, severity, customer_impact_scope, fields, etc.)
                     and data.relationships (commander_user, etc.).

        Returns:
            API response with created incident details.
        """
        return self._request("POST", "/api/v2/incidents", json_data=payload)

    def update_incident(self, incident_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Update an incident.

        Args:
            incident_id: ID of the incident to update.
            payload: Update payload with data.attributes to modify.

        Returns:
            API response with updated incident details.
        """
        return self._request("PATCH", f"/api/v2/incidents/{incident_id}", json_data=payload)

    def list_incidents(
        self, query: str = "state:(active OR stable)", page_size: int = 100
    ) -> Dict[str, Any]:
        """
        Search incidents with ``GET /api/v2/incidents/search`` (all pages).

        ``GET /api/v2/incidents`` takes no filter (only page[size]/page[offset])
        and silently ignores a ``filter`` param, so it returns every incident
        in the org. The search endpoint takes a facet query such as
        ``teams:dd-demo-retail AND state:(active OR stable)``. Incidents have
        no tags, so ``tag:...`` is a 400; scope by the ``teams`` field.

        Args:
            query: Incident search query (facets joined by AND, values by OR).
            page_size: Page size (API max 100).

        Returns:
            ``{"data": [<incident data>...]}``, the incident objects unwrapped
            from the search envelope so callers see ``id`` / ``attributes``.
        """
        incidents: List[Dict[str, Any]] = []
        offset = 0
        while True:
            params = {"query": query, "page[size]": page_size, "page[offset]": offset}
            response = self._request("GET", "/api/v2/incidents/search", params=params)
            attrs = (response.get("data") or {}).get("attributes") or {}
            page = [item.get("data", item) for item in attrs.get("incidents") or []]
            incidents.extend(page)
            if len(page) < page_size:
                break
            offset += page_size
        return {"data": incidents}

    def add_incident_timeline(self, incident_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Add a timeline entry to an incident.

        Args:
            incident_id: ID of the incident.
            payload: Timeline entry payload with content and timestamp.

        Returns:
            API response.
        """
        return self._request("POST", f"/api/v2/incidents/{incident_id}/timeline", json_data=payload)

    # ===== Case Management API =====

    def create_case(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a new case via Datadog Case Management API.

        Args:
            payload: Case payload with data.attributes (title, description, priority, type, status, etc.)
                     and data.relationships.

        Returns:
            API response with created case details.
        """
        return self._request("POST", "/api/v2/cases", json_data=payload)

    def update_case(self, case_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Update a case.

        Args:
            case_id: ID of the case to update.
            payload: Update payload with data.attributes to modify.

        Returns:
            API response with updated case details.
        """
        return self._request("PATCH", f"/api/v2/cases/{case_id}", json_data=payload)

    def close_case(self, case_id: str) -> Dict[str, Any]:
        """Transition a case to CLOSED status.

        The dedicated /close action endpoint does not exist in the v2 API.
        Status changes go through POST /api/v2/cases/{id}/status instead.
        """
        return self._request(
            "POST",
            f"/api/v2/cases/{case_id}/status",
            json_data={"data": {"type": "case", "attributes": {"status": "CLOSED"}}},
        )

    def archive_case(self, case_id: str) -> Dict[str, Any]:
        """Archive a case so it no longer appears in the Cases UI default view.

        Body type is the singular "case" (not "cases") per the CaseEmptyRequest schema.
        """
        return self._request(
            "POST",
            f"/api/v2/cases/{case_id}/archive",
            json_data={"data": {"type": "case"}},
        )

    def list_cases(self, filter_query: Optional[str] = None) -> Dict[str, Any]:
        """
        List cases, paging through every result.

        The /api/v2/cases endpoint paginates with page[size] / page[number].
        Without pagination, teardown only sees the first page, so older
        toolkit-managed cases survive across demo runs.

        Args:
            filter_query: Optional filter query.

        Returns:
            API response shaped as {"data": [<all pages>]}.
        """
        page_size = 100
        page_number = 1  # Cases API uses 1-indexed pages (page 0 → 400)
        all_cases: List[Dict[str, Any]] = []
        params: Dict[str, Any] = {"page[size]": page_size}
        if filter_query:
            params["filter"] = filter_query

        while True:
            params["page[number]"] = page_number
            response = self._request("GET", "/api/v2/cases", params=params)
            page = response.get("data", []) or []
            all_cases.extend(page)
            if len(page) < page_size:
                break
            page_number += 1

        return {"data": all_cases}

    # ===== Case Management Projects API =====

    def list_case_projects(self) -> Dict[str, Any]:
        """
        List all Case Management projects.

        Returns:
            API response with projects list.
        """
        return self._request("GET", "/api/v2/cases/projects")

    def create_case_project(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create a new Case Management project.

        Args:
            payload: Project payload with data.attributes (name, key, team_uuid).

        Returns:
            API response with created project details.
        """
        return self._request("POST", "/api/v2/cases/projects", json_data=payload)

    def update_case_project(self, project_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Update a Case Management project (e.g., to set team ownership via team_uuid).

        Args:
            project_id: ID of the project to update.
            payload: Project payload with data.attributes (e.g., team_uuid).

        Returns:
            API response with updated project details.
        """
        return self._request("PATCH", f"/api/v2/cases/projects/{project_id}", json_data=payload)

    # ===== Sensitive Data Scanner API (v2) =====
    #
    # SDS uses fingerprint-based optimistic locking: every mutating request
    # must include the current fingerprint in meta.fingerprint, and the
    # response returns a new fingerprint that must be used for the next write.
    # All calls must therefore be sequential within a single deploy/teardown.

    def get_sds_config(self) -> Dict[str, Any]:
        """Return the full SDS config including the root config ID, groups, and rules."""
        return self._request("GET", "/api/v2/sensitive-data-scanner/config")

    def create_sds_group(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create an SDS scanning group.

        Args:
            payload: Request body with data (type + attributes + relationships.configuration).

        Returns:
            API response with the new group id.
        """
        return self._request(
            "POST",
            "/api/v2/sensitive-data-scanner/config/groups",
            json_data=payload,
        )

    def delete_sds_group(self, group_id: str) -> Dict[str, Any]:
        """
        Delete an SDS scanning group (and its rules, which are auto-deleted).

        Args:
            group_id: ID of the group to delete.

        Returns:
            API response.
        """
        return self._request(
            "DELETE",
            f"/api/v2/sensitive-data-scanner/config/groups/{group_id}",
        )

    def create_sds_rule(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """
        Create an SDS scanning rule inside an existing group.

        Args:
            payload: Request body with data (type + attributes + relationships.group).

        Returns:
            API response with the new rule id.
        """
        return self._request(
            "POST",
            "/api/v2/sensitive-data-scanner/config/rules",
            json_data=payload,
        )

    def delete_sds_rule(self, rule_id: str) -> Dict[str, Any]:
        """
        Delete an SDS scanning rule.

        Args:
            rule_id: ID of the rule to delete.

        Returns:
            API response.
        """
        return self._request(
            "DELETE",
            f"/api/v2/sensitive-data-scanner/config/rules/{rule_id}",
        )

    # ===== Teams API (v2) =====

    def get_current_user(self) -> Dict[str, Any]:
        """Return the user associated with the current APP key."""
        return self._request("GET", "/api/v2/current_user")

    def find_team_by_handle(self, handle: str) -> Optional[Dict[str, Any]]:
        """Return the team dict for a given handle, or None if it doesn't exist."""
        try:
            response = self._request("GET", "/api/v2/team", params={"filter[keyword]": handle})
            for team in response.get("data", []):
                if team.get("attributes", {}).get("handle") == handle:
                    return team
        except RuntimeError:
            pass
        return None

    def create_team(self, handle: str, name: str, description: str = "") -> str:
        """Create a team and return its ID. Idempotent — returns existing ID if found."""
        existing = self.find_team_by_handle(handle)
        if existing:
            logger.info("Team '%s' already exists (id=%s)", handle, existing["id"])
            return existing["id"]
        payload = {
            "data": {
                "type": "teams",
                "attributes": {
                    "handle": handle,
                    "name": name,
                    "description": description,
                },
            }
        }
        response = self._request("POST", "/api/v2/team", json_data=payload)
        return response["data"]["id"]

    def add_team_member(self, team_id: str, user_id: str) -> Dict[str, Any]:
        """Add a user to a team. Silently succeeds if the user is already a member."""
        payload = {
            "data": {
                "type": "team_memberships",
                "attributes": {"role": None},
                "relationships": {
                    "user": {"data": {"id": user_id, "type": "users"}}
                },
            }
        }
        try:
            return self._request("POST", f"/api/v2/team/{team_id}/memberships", json_data=payload)
        except RuntimeError as e:
            if "already" in str(e).lower() or "409" in str(e):
                logger.info("User %s already a member of team %s", user_id, team_id)
                return {}
            raise

    def delete_team(self, team_id: str) -> Dict[str, Any]:
        """Delete a team by ID. Memberships cascade automatically."""
        return self._request("DELETE", f"/api/v2/team/{team_id}")

    # ===== Metrics Query API =====

    def query_metrics(self, query: str, from_ts: int, to_ts: int) -> Dict[str, Any]:
        """
        Query a metric time series via GET /api/v1/query.

        Args:
            query: Datadog metrics query string, e.g.
                   "avg:finserv.authorization.throughput_tps{*}"
            from_ts: Start of the query window as a Unix timestamp (seconds).
            to_ts:   End of the query window as a Unix timestamp (seconds).

        Returns:
            API response with a "series" list; each series has a "pointlist"
            of [timestamp_ms, value] pairs.  An empty "series" means no data.
        """
        return self._request("GET", "/api/v1/query", params={
            "query": query,
            "from": from_ts,
            "to": to_ts,
        })

    # ===== Metrics Submission API (v2) =====

    def submit_series(self, series: List[Dict[str, Any]]) -> Dict[str, Any]:
        """
        Submit metric points via POST /api/v2/series.

        Each series item follows the v2 schema:
            {
              "metric": "wm.truck.load_pct",
              "type": 3,                       # 0 unspecified, 1 count, 2 rate, 3 gauge
              "points": [{"timestamp": <unix_s>, "value": <float>}],
              "resources": [{"name": "wm-truck-0042", "type": "host"}],
              "tags": ["metro:houston", "dd-demo-toolkit:true"],
            }

        A ``resources`` entry of type ``host`` is what makes the named value
        materialize as a distinct host object in the Infrastructure list /
        Host Map — this is how the fleet-at-scale simulator turns one process
        into hundreds of synthetic hosts without any cloud instances.

        Args:
            series: List of v2 series dicts (see schema above).

        Returns:
            API response ({"errors": []} on success).
        """
        return self._request("POST", "/api/v2/series", json_data={"series": series})

    def update_host_tags(self, host: str, tags: List[str],
                         source: str = "user") -> Dict[str, Any]:
        """
        Replace the host-level tags for a single host (PUT /api/v1/tags/hosts).

        Host tags (as opposed to metric tags) attach to the host object itself,
        so they drive Host Map grouping/colouring and the infra-list facets
        (e.g. ``region``, ``metro``, ``instance-type``). Uses PUT (replace)
        rather than POST (add) so re-running the emitter is idempotent instead
        of accumulating duplicate tags.

        Args:
            host: Host name (must match the series ``resources`` host name).
            tags: Full tag list to set on the host (``key:value`` strings).
            source: Datadog tag source — must be a recognized value (e.g.
                "user", "chef", "aws"). Defaults to "user" for API-set tags;
                arbitrary labels return 404 "Provided source does not exist".

        Returns:
            API response with the host's tags.
        """
        return self._request(
            "PUT", f"/api/v1/tags/hosts/{host}",
            json_data={"tags": tags}, params={"source": source},
        )
