"""Data models for the vulnerability scanner.

Plain ``@dataclass`` objects with ``to_dict``/``from_dict`` helpers so the
whole report can be (de)serialised to JSON for wikicache storage, Obsidian
export, and the frontend 3D graph -- no pydantic dependency needed here.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

# ---------------------------------------------------------------------------
# Severity helpers
# ---------------------------------------------------------------------------

SEVERITY_ORDER = {
    "CRITICAL": 4,
    "HIGH": 3,
    "MEDIUM": 2,
    "LOW": 1,
    "UNKNOWN": 0,
}

# Stable ordering for display / counts.
SEVERITY_RANKS = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "UNKNOWN"]


def severity_from_score(score: Optional[float]) -> str:
    """Map a numeric CVSS base score (0.0-10.0) onto a severity label using
    the standard CVSS v3 thresholds."""
    if score is None:
        return "UNKNOWN"
    try:
        s = float(score)
    except (TypeError, ValueError):
        return "UNKNOWN"
    if s >= 9.0:
        return "CRITICAL"
    if s >= 7.0:
        return "HIGH"
    if s >= 4.0:
        return "MEDIUM"
    if s > 0.0:
        return "LOW"
    return "UNKNOWN"


# ---------------------------------------------------------------------------
# Core records
# ---------------------------------------------------------------------------


@dataclass
class Dependency:
    """A single resolved dependency found in the repo's manifests/lockfiles."""

    name: str
    version: str
    ecosystem: str  # OSV ecosystem: npm, PyPI, Go, crates.io, Maven, RubyGems, Packagist, NuGet
    category: str = "dependency"  # client | server | dependency
    dev: bool = False
    direct: bool = True  # declared in a manifest; False when only a lockfile pins it (transitive)
    source_files: List[str] = field(default_factory=list)  # manifests where it was declared
    usage_files: List[str] = field(default_factory=list)  # code files that import/use it

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class CVEFinding:
    """A known vulnerability affecting an installed dependency.

    The ``ai_*`` fields are filled in later by ``llm_analyzer``; they default
    to empty so a report can be persisted before/without LLM enrichment.
    """

    id: str  # "CVE-2024-XXXXX" or "GHSA-xxxx"
    aliases: List[str] = field(default_factory=list)
    package_name: str = ""
    package_ecosystem: str = ""
    installed_version: str = ""
    fixed_version: Optional[str] = None
    severity: str = "UNKNOWN"  # CRITICAL | HIGH | MEDIUM | LOW | UNKNOWN
    cvss_score: Optional[float] = None
    summary: str = ""
    details: str = ""
    references: List[str] = field(default_factory=list)
    published: str = ""
    cwe_ids: List[str] = field(default_factory=list)
    category: str = "dependency"  # inherited from the dependency
    dev: bool = False
    source_files: List[str] = field(default_factory=list)
    usage_files: List[str] = field(default_factory=list)
    cvss_vector: str = ""  # CVSS:3.1/AV:N/... as published (score computed from it when missing)
    direct: bool = True  # declared in a manifest (False: only pinned by a lockfile = transitive)
    # Functions/classes/modules the advisory names as the vulnerable code (OSV
    # ecosystem_specific.imports for Go, code identifiers quoted in the advisory text).
    vulnerable_symbols: List[str] = field(default_factory=list)
    # Concrete places in the repo where the package is imported/used:
    # [{"file": "src/x.py", "line": 12, "code": "yaml.load(data)", "kind": "import|use|symbol"}]
    usage_evidence: List[Dict[str, Any]] = field(default_factory=list)
    # Static reachability verdict: vulnerable_symbol_used | imported | imported_symbol_not_seen |
    # not_imported | unknown (see dep_parser.assess_reachability)
    reachability: str = "unknown"
    upgrade_command: str = ""  # exact command/edit that applies the fix for this ecosystem
    # LLM-generated fields
    ai_impact_analysis: str = ""
    ai_exploitability: str = ""  # exhaustive attacker-perspective description
    ai_exploit_vector: str = ""  # short attack path/prerequisites, e.g. "remote, unauthenticated"
    ai_exploit_plan: str = ""  # concrete numbered steps an attacker would follow, tailored to this app
    ai_remediation: str = ""
    ai_reachability: str = ""  # the model's reachability verdict + reasoning grounded in the evidence
    ai_verification: str = ""  # how to confirm the fix (test / command / request to replay)
    ai_priority: int = 0  # 1-5

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# 3D graph model (consumed directly by the frontend)
# ---------------------------------------------------------------------------


@dataclass
class GraphNode:
    id: str
    type: str  # package | cve | file | cwe | fix
    label: str
    severity: Optional[str] = None  # for cve nodes
    cvss_score: Optional[float] = None
    cve_count: Optional[int] = None  # for package nodes
    group: Optional[str] = None  # category for package nodes
    # Meaning carried by the node itself (all optional, additive):
    #   package/cve -> reachability verdict (worst case across findings)
    #   package     -> dev / direct dependency flags
    #   cwe         -> human-readable weakness name
    #   fix         -> the upgrade target + exact command
    #   file        -> how the package is used there (import/use/symbol)
    reachability: Optional[str] = None
    dev: Optional[bool] = None
    direct: Optional[bool] = None
    title: Optional[str] = None
    command: Optional[str] = None
    kind: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class GraphLink:
    source: str
    target: str
    label: str  # AFFECTED_BY | CATEGORIZED_AS | USES | FIXED_IN

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class GraphData:
    nodes: List[GraphNode] = field(default_factory=list)
    links: List[GraphLink] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "nodes": [n.to_dict() for n in self.nodes],
            "links": [link.to_dict() for link in self.links],
        }


# ---------------------------------------------------------------------------
# Aggregate report
# ---------------------------------------------------------------------------


@dataclass
class VulnReport:
    """The full vulnerability report persisted to wikicache and shipped to the
    frontend. ``to_dict`` is the canonical JSON shape stored on disk."""

    repo_url: str = ""
    repo_type: str = ""
    owner: str = ""
    repo: str = ""
    language: str = "en"
    generated_at: str = ""
    provider: str = ""
    model: str = ""
    # Counts by severity
    counts: Dict[str, int] = field(default_factory=lambda: {s: 0 for s in SEVERITY_RANKS})
    total_findings: int = 0
    total_dependencies_scanned: int = 0
    # Findings split into the three wiki subsections
    client_findings: List[Dict[str, Any]] = field(default_factory=list)
    server_findings: List[Dict[str, Any]] = field(default_factory=list)
    dependency_findings: List[Dict[str, Any]] = field(default_factory=list)
    all_findings: List[Dict[str, Any]] = field(default_factory=list)
    # The deps that were scanned (name@version, for transparency)
    scanned_dependencies: List[Dict[str, Any]] = field(default_factory=list)
    # Interactive graph. Defaults to an empty (not missing) nodes/links shape
    # -- the frontend types this as required GraphData and reads graph.nodes
    # unconditionally, so a report saved before this field existed (or any
    # other malformed/legacy record) must still produce something it can
    # render instead of crashing the whole Security Analysis panel.
    graph: Dict[str, Any] = field(default_factory=lambda: {"nodes": [], "links": []})
    # Whether LLM analysis was run
    ai_analyzed: bool = False
    # Optional Docker-toolkit pass over the repo (gitleaks secret detection +
    # semgrep SAST) -- see api.web_vuln_scanner.docker_tools.run_code_scan_toolkit.
    # Uses the same finding shape as the web scanner (WebFinding.to_dict())
    # since these are file/line findings, not package/CVE findings.
    code_scan_findings: List[Dict[str, Any]] = field(default_factory=list)
    code_scan_ran: bool = False
    # Consolidated, prioritized "Suggested Solutions" page -- see
    # api.vuln_common.remediation.build_remediation_plan. Every scan type
    # (dependency/web/code) produces one of these.
    remediation_plan: Dict[str, Any] = field(default_factory=dict)
    # Consolidated, prioritized "Exploitation Playbook" page (attacker's-
    # perspective mirror of remediation_plan) -- see
    # api.vuln_common.exploitation.build_exploitation_plan.
    exploitation_plan: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "VulnReport":
        known = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in (data or {}).items() if k in known}
        return cls(**filtered)


def build_graph(findings: List[CVEFinding], deps: List[Dependency]) -> GraphData:
    """Build the interactive graph (Package / CVE / File / CWE / Fix nodes)
    from the findings + dependencies. Node/link ids are stable strings so the
    frontend can key on them."""
    g = GraphData()
    seen_nodes: set[str] = set()
    seen_links: set[tuple] = set()

    def add_node(node: GraphNode) -> None:
        if node.id in seen_nodes:
            return
        seen_nodes.add(node.id)
        g.nodes.append(node)

    def add_link(source: str, target: str, label: str) -> None:
        key = (source, target, label)
        if key in seen_links:
            return
        seen_links.add(key)
        g.links.append(GraphLink(source=source, target=target, label=label))

    from api.vuln_common.remediation import _version_key
    from api.vuln_scanner.cwe_names import cwe_name

    by_package: Dict[str, List[CVEFinding]] = {}
    for f in findings:
        by_package.setdefault(f"{f.package_ecosystem}:{f.package_name}", []).append(f)
    dep_by_key = {f"{d.ecosystem}:{d.name}": d for d in deps}

    for pkg_key, items in by_package.items():
        first = items[0]
        dep = dep_by_key.get(pkg_key)
        pkg_node = f"pkg:{pkg_key}"
        add_node(GraphNode(
            id=pkg_node,
            type="package",
            label=f"{first.package_name}@{dep.version if dep else first.installed_version}",
            cve_count=len({f.id for f in items}),
            group=dep.category if dep else first.category,
            reachability=worst_reachability(f.reachability for f in items),
            dev=all(f.dev for f in items),
            direct=any(f.direct for f in items),
        ))

        # One fix per package, like the remediation plan: the lowest version
        # that closes EVERY advisory on it (per-CVE "fix x.y" nodes used to
        # show several targets for one package, none of them the right one).
        fixed = [f.fixed_version for f in items if f.fixed_version]
        fix_node = ""
        if fixed:
            target = max(fixed, key=_version_key)
            fix_node = f"fix:{pkg_key}"
            try:
                from api.vuln_scanner.evidence import upgrade_command

                command = upgrade_command(first, target)
            except Exception:  # noqa: BLE001 - a missing command must not drop the node
                command = ""
            add_node(GraphNode(
                id=fix_node,
                type="fix",
                label=f"{first.package_name} → {target}",
                title=target,
                command=command or None,
            ))

        for f in items:
            cve_node = f"cve:{f.id}"
            add_node(GraphNode(
                id=cve_node,
                type="cve",
                label=f.id,
                severity=f.severity,
                cvss_score=f.cvss_score,
                reachability=f.reachability or "unknown",
            ))
            add_link(pkg_node, cve_node, "AFFECTED_BY")
            for cwe in f.cwe_ids:
                cwe_node = f"cwe:{cwe}"
                add_node(GraphNode(id=cwe_node, type="cwe", label=cwe, title=cwe_name(cwe)))
                add_link(cve_node, cwe_node, "CATEGORIZED_AS")
            if fix_node and f.fixed_version:
                add_link(cve_node, fix_node, "FIXED_IN")

        # Files: where the package is actually imported/used, from the
        # file:line evidence (strongest kind per file), else the plain list.
        kinds: Dict[str, str] = {}
        for f in items:
            for hit in f.usage_evidence or []:
                path = str(hit.get("file") or "")
                if path:
                    kinds[path] = _stronger_kind(kinds.get(path), str(hit.get("kind") or "use"))
        if not kinds:
            for f in items:
                for path in f.usage_files or []:
                    kinds.setdefault(path, "use")
        for path, kind in list(kinds.items())[:8]:  # cap per package for readability
            file_node = f"file:{path}"
            add_node(GraphNode(id=file_node, type="file", label=path, kind=kind))
            add_link(file_node, pkg_node, _FILE_LINK_LABELS.get(kind, "USES"))

    # One advisory can hit several packages and is drawn once: its
    # reachability is the worst case over every package it affects.
    by_cve: Dict[str, List[str]] = {}
    for f in findings:
        by_cve.setdefault(f.id, []).append(f.reachability or "unknown")
    for node in g.nodes:
        if node.type == "cve":
            node.reachability = worst_reachability(by_cve.get(node.label, []))
    return g


# Most to least dangerous; a package/CVE node shows the worst case.
REACHABILITY_ORDER = [
    "vulnerable_symbol_used", "imported", "imported_symbol_not_seen", "unknown", "not_imported",
]
_KIND_ORDER = ["symbol", "use", "import"]
_FILE_LINK_LABELS = {"symbol": "CALLS_VULNERABLE", "use": "USES", "import": "IMPORTS"}


def worst_reachability(values) -> str:
    seen = [v for v in values if v in REACHABILITY_ORDER]
    return min(seen, key=REACHABILITY_ORDER.index) if seen else "unknown"


def _stronger_kind(current: Optional[str], new: str) -> str:
    new = new if new in _KIND_ORDER else "use"
    if current is None:
        return new
    return min((current, new), key=_KIND_ORDER.index)


def rebuild_graph_from_report(report: Dict[str, Any]) -> Dict[str, Any]:
    """Recompute a stored report's graph from its findings with the current
    builder, so reports saved by older versions get the current node meaning
    without rescanning. Leaves the report untouched when it has no findings or
    they cannot be read."""
    raw = report.get("all_findings")
    if not isinstance(raw, list) or not raw:
        return report
    fields = CVEFinding.__dataclass_fields__
    try:
        findings = [
            CVEFinding(**{k: v for k, v in item.items() if k in fields})
            for item in raw if isinstance(item, dict) and item.get("package_name")
        ]
    except (TypeError, ValueError):
        return report
    if findings:
        report["graph"] = build_graph(findings, []).to_dict()
    return report