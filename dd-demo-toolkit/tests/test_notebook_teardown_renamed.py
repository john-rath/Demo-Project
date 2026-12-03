"""
Regression: renaming a notebook in notebooks.yaml orphaned the copy already
deployed under the old name, because teardown matched by name only (the
Notebooks API rejects our vertical/dd-demo-toolkit tag keys). Teardown now
also matches the `team:dd-demo-<vertical>` tag the deploy payload sets.
Hermetic: in-memory fake API client + tmp_path.
"""

import textwrap
from pathlib import Path

from dd_demo_toolkit.resources.notebooks import NotebookManager


class FakeNotebookAPI:
    def __init__(self, notebooks):
        self.notebooks = notebooks
        self.deleted = []

    def list_notebooks(self):
        return {"data": self.notebooks}

    def delete_notebook(self, notebook_id):
        self.deleted.append(notebook_id)
        return {}


def _nb(nb_id, name, tags):
    return {"id": nb_id, "attributes": {"name": name, "tags": tags}}


def _verticals(tmp_path: Path) -> Path:
    (tmp_path / "retail").mkdir()
    (tmp_path / "retail" / "notebooks.yaml").write_text(textwrap.dedent("""\
        notebooks:
          - name: "LOFT Checkout RCA"
    """))
    return tmp_path


def test_teardown_removes_a_notebook_renamed_since_deploy(tmp_path):
    api = FakeNotebookAPI([
        _nb(1, "LOFT Checkout RCA", ["team:dd-demo-retail"]),          # current name
        _nb(2, "LOFT Checkout — RCA", ["team:dd-demo-retail"]),        # old name, still deployed
        _nb(3, "Customer's own notebook", ["team:payments"]),          # not ours
        _nb(4, "Healthcare RCA", ["team:dd-demo-healthcare"]),         # another vertical
    ])
    result = NotebookManager(verticals_dir=str(_verticals(tmp_path))).teardown(api, "retail")
    assert sorted(api.deleted) == [1, 2]
    assert result["total_deleted"] == 2


def test_all_verticals_sweep_matches_any_toolkit_team_tag(tmp_path):
    api = FakeNotebookAPI([
        _nb(2, "LOFT Checkout — RCA", ["team:dd-demo-retail"]),
        _nb(3, "Customer's own notebook", ["team:payments"]),
        _nb(4, "Healthcare RCA", ["team:dd-demo-healthcare"]),
        _nb(5, "Untagged", None),
    ])
    NotebookManager(verticals_dir=str(_verticals(tmp_path))).teardown(api, None)
    assert sorted(api.deleted) == [2, 4]
