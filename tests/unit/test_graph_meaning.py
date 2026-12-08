"""Graph nodes and wiki memory carry meaning, not just ids."""

import dataclasses

from api.memory.wiki_graph import mermaid_summaries
from api.vuln_scanner.models import CVEFinding, build_graph, rebuild_graph_from_report

_FIELDS = {f.name for f in dataclasses.fields(CVEFinding)}


def _finding(**overrides) -> CVEFinding:
    base = dict(
        id="GHSA-1", package_name="lodash", package_ecosystem="npm", installed_version="4.17.0",
        fixed_version="4.17.12", severity="HIGH", cvss_score=7.5, cwe_ids=["CWE-1321"],
        category="client", usage_files=["src/a.js"],
    )
    base.update(overrides)
    return CVEFinding(**{k: v for k, v in base.items() if k in _FIELDS})


def _nodes(graph):
    return {n["id"]: n for n in graph["nodes"]}


def test_one_fix_per_package_closes_every_advisory():
    graph = build_graph([_finding(), _finding(id="GHSA-2", fixed_version="4.17.21")], []).to_dict()
    nodes = _nodes(graph)
    fixes = [n for n in nodes.values() if n["type"] == "fix"]
    assert len(fixes) == 1
    assert fixes[0]["label"] == "lodash → 4.17.21"
    assert "4.17.21" in (fixes[0]["command"] or "")
    fixed_in = {(l["source"], l["target"]) for l in graph["links"] if l["label"] == "FIXED_IN"}
    assert fixed_in == {("cve:GHSA-1", "fix:npm:lodash"), ("cve:GHSA-2", "fix:npm:lodash")}


def test_nodes_carry_reachability_cwe_names_and_file_evidence():
    graph = build_graph([
        _finding(reachability="not_imported"),
        _finding(id="GHSA-2", reachability="vulnerable_symbol_used",
                 usage_evidence=[{"file": "src/b.js", "line": 3, "code": "_.merge(a, b)", "kind": "symbol"}]),
    ], []).to_dict()
    nodes = _nodes(graph)
    assert nodes["pkg:npm:lodash"]["reachability"] == "vulnerable_symbol_used"
    assert nodes["cve:GHSA-1"]["reachability"] == "not_imported"
    assert nodes["cwe:CWE-1321"]["title"] == "Prototype Pollution"
    assert nodes["file:src/b.js"]["kind"] == "symbol"
    assert {"source": "file:src/b.js", "target": "pkg:npm:lodash", "label": "CALLS_VULNERABLE"} in graph["links"]


def test_shared_advisory_takes_worst_reachability():
    graph = build_graph([
        _finding(id="GHSA-9", reachability="not_imported"),
        _finding(id="GHSA-9", package_name="lodash-es", reachability="imported"),
    ], []).to_dict()
    assert _nodes(graph)["cve:GHSA-9"]["reachability"] == "imported"


def test_stored_report_graph_is_rebuilt_from_findings():
    report = {"all_findings": [dataclasses.asdict(_finding())],
              "graph": {"nodes": [{"id": "fix:GHSA-1", "type": "fix", "label": "fix 4.17.12"}], "links": []}}
    nodes = _nodes(rebuild_graph_from_report(report)["graph"])
    assert "fix:npm:lodash" in nodes and "fix:GHSA-1" not in nodes


def test_report_without_findings_is_left_alone():
    report = {"all_findings": [], "graph": {"nodes": [], "links": []}}
    assert rebuild_graph_from_report(report) is report


def test_mermaid_flowchart_becomes_readable_edges():
    page = """Intro
```mermaid
graph TD
    A[Launcher launch.py] --> B[Flask server]
    B -->|reads| C[(translations.db)]
```"""
    [(kind, text)] = mermaid_summaries(page)
    assert kind == "graph"
    assert "Launcher launch.py → Flask server" in text
    assert "Flask server → translations.db (reads)" in text


def test_mermaid_sequence_uses_participant_aliases():
    page = """```mermaid
sequenceDiagram
    participant U as User
    participant S as Server
    U->>S: POST /translate
    S-->>U: 200 OK
```"""
    [(kind, text)] = mermaid_summaries(page)
    assert kind == "sequenceDiagram"
    assert text == "User → Server: POST /translate; Server → User: 200 OK"


def test_mermaid_inline_labels_and_quoted_operators():
    page = """```mermaid
graph TD
  B{"Provider ok"} -- no --> E1["Error 400"]
  D --> F{"searched == true"}
```"""
    [(_, text)] = mermaid_summaries(page)
    assert text == "Provider ok → Error 400 (no); D → searched == true"
