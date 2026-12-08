"""
Per-vertical extensions: Datadog assets the generic YAML/JSON managers can't
express (for retail: Data Observability monitors, an APM retention filter, the
KnitWell Synthetics tests), deployed and torn down with everything else so a UI
Deploy (`setup --clean`) rebuilds them and a teardown leaves nothing behind.

A vertical opts in with ``verticals/<name>/extensions.py`` exposing

    deploy(api_client, vertical_name, dry_run) -> result dict
    teardown(api_client, vertical_name, dry_run) -> result dict

using the standard result keys (``total_created`` / ``total_deleted`` /
``total_errors``). Verticals without the file are a no-op.
"""

import importlib.util
import logging
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, Optional

from dd_demo_toolkit.utils.dd_api import DatadogAPIClient

logger = logging.getLogger(__name__)

EXTENSIONS_FILE = "extensions.py"


class ExtensionManager:
    """Runs each vertical's optional ``extensions.py`` hooks."""

    def __init__(self, verticals_dir: str = "verticals") -> None:
        self.verticals_dir = Path(verticals_dir)

    @staticmethod
    def load(vertical_path: Path) -> Optional[ModuleType]:
        path = Path(vertical_path) / EXTENSIONS_FILE
        if not path.is_file():
            return None
        spec = importlib.util.spec_from_file_location(f"dd_demo_extensions_{path.parent.name}", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def deploy(
        self,
        vertical_path: str,
        api_client: DatadogAPIClient,
        tags: Optional[Dict[str, str]] = None,
        dry_run: bool = False,
        vertical_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        module = self.load(Path(vertical_path))
        if module is None or not hasattr(module, "deploy"):
            return {"total_created": 0, "total_errors": 0}
        return module.deploy(api_client, vertical_name or Path(vertical_path).name, dry_run)

    def teardown(
        self,
        api_client: DatadogAPIClient,
        vertical_name: Optional[str],
        dry_run: bool = False,
    ) -> Dict[str, Any]:
        """One vertical's hook, or every vertical's in an all-verticals sweep."""
        if vertical_name is not None:
            paths = [self.verticals_dir / vertical_name]
        else:
            paths = sorted(p for p in self.verticals_dir.iterdir() if (p / EXTENSIONS_FILE).is_file())
        result = {"total_deleted": 0, "total_errors": 0, "errors": []}
        for path in paths:
            module = self.load(path)
            if module is None or not hasattr(module, "teardown"):
                continue
            try:
                r = module.teardown(api_client, vertical_name or path.name, dry_run)
            except Exception as e:  # one vertical's hook must not stop the sweep
                logger.error("extensions teardown failed for %s: %s", path.name, e)
                result["errors"].append(f"{path.name}: {e}")
                result["total_errors"] += 1
                continue
            result["total_deleted"] += r.get("total_deleted", 0)
            result["total_errors"] += r.get("total_errors", 0)
            result["errors"] += r.get("errors", [])
        return result
