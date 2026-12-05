"""Builds a consolidated, prioritized "Suggested Solutions" plan from any
vulnerability report's findings -- dependency CVEs (api.vuln_scanner),
website security findings (api.web_vuln_scanner), or code-scan findings
(gitleaks/semgrep, also web_vuln_scanner's WebFinding shape). Every scan
type produces one of these as its own report page/section, per the product
requirement that all vulnerability analyses include a suggested-solutions
page, not just per-finding remediation text scattered across the report.

Findings arrive as plain dicts (already-serialized CVEFinding/WebFinding),
so this has no dependency on either scanner's dataclasses -- it only reads
duck-typed fields that both shapes provide under compatible names.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

SEVERITY_RANK = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3, "INFO": 4, "UNKNOWN": 5}


@dataclass
class RemediationStep:
    """One actionable step -- a single remediation instruction that may
    apply to several findings (e.g. "Upgrade lodash to 4.17.21" covers every
    CVE that upgrade happens to fix)."""

    action: str  # the remediation text itself (deduped/normalized)
    severity: str  # worst severity among the findings this step resolves
    finding_ids: List[str] = field(default_factory=list)
    finding_titles: List[str] = field(default_factory=list)
    category: str = ""  # dominant category among grouped findings
    affected_count: int = 0
    command: str = ""  # exact command/edit to apply (dependency upgrades)
    locations: List[str] = field(default_factory=list)  # file:line where the issue/usage is

    def to_dict(self) -> Dict[str, Any]:
        return {
            "action": self.action,
            "severity": self.severity,
            "finding_ids": self.finding_ids,
            "finding_titles": self.finding_titles,
            "category": self.category,
            "affected_count": self.affected_count,
            "command": self.command,
            "locations": self.locations,
        }


@dataclass
class RemediationPlan:
    """The full suggested-solutions page for one report."""

    steps: List[RemediationStep] = field(default_factory=list)
    summary: str = ""
    total_findings_covered: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "steps": [s.to_dict() for s in self.steps],
            "summary": self.summary,
            "total_findings_covered": self.total_findings_covered,
        }


def _normalize_action(text: str) -> str:
    """Collapse whitespace/punctuation variance so near-identical
    remediation strings (e.g. from the same CVE template with a slightly
    different version number) still group together on their stable prefix
    when the version is the only difference."""
    return re.sub(r"\s+", " ", text.strip().lower())


def _extract_action(finding: Dict[str, Any]) -> Optional[str]:
    """Pull the best available remediation text from either finding shape.
    CVEFinding uses ai_remediation; WebFinding uses remediation."""
    for key in ("ai_remediation", "remediation"):
        val = finding.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _finding_severity(finding: Dict[str, Any]) -> str:
    sev = str(finding.get("severity") or "UNKNOWN").upper()
    return sev if sev in SEVERITY_RANK else "UNKNOWN"


def _finding_title(finding: Dict[str, Any]) -> str:
    return (finding.get("title") or finding.get("id") or
            f"{finding.get('package_name', '')}@{finding.get('installed_version', '')}".strip("@") or
            "Untitled finding")


def _version_key(v: str):
    parts = []
    for tok in re.split(r"[.\-+]", str(v).lstrip("v")):
        m = re.match(r"\d+", tok)
        parts.append(int(m.group()) if m else -1)
    return tuple(parts)


def _package_upgrade_steps(findings: List[Dict[str, Any]]) -> tuple:
    """One step per vulnerable package (and installed version): upgrade to the
    LOWEST version that fixes EVERY advisory on it -- per-CVE advice ("upgrade
    to 1.2.4" for one CVE and "to 1.3.0" for another) made people upgrade twice
    or stop at a version that still had the other bug. Returns (steps, handled ids)."""
    from api.vuln_scanner.evidence import upgrade_command
    from api.vuln_scanner.models import CVEFinding

    groups: Dict[tuple, List[Dict[str, Any]]] = defaultdict(list)
    for f in findings:
        if f.get("ai_dismissed") or not f.get("package_name") or not f.get("package_ecosystem"):
            continue
        groups[(f["package_ecosystem"], f["package_name"], f.get("installed_version", ""))].append(f)
    steps: List[RemediationStep] = []
    handled: set = set()
    for (eco, name, installed), items in groups.items():
        fixed = [i.get("fixed_version") for i in items if i.get("fixed_version")]
        unfixed = [i.get("id", "") for i in items if not i.get("fixed_version")]
        worst = min((_finding_severity(i) for i in items), key=lambda s: SEVERITY_RANK.get(s, 5))
        ids = [i.get("id", "") for i in items]
        locs: List[str] = []
        for i in items:
            for h in (i.get("usage_evidence") or [])[:4]:
                loc = f"{h.get('file')}:{h.get('line')}"
                if loc not in locs:
                    locs.append(loc)
        cmd = ""
        if fixed:
            target = max(fixed, key=_version_key)
            known = {k: v for k, v in items[0].items() if k in CVEFinding.__dataclass_fields__}
            try:
                cmd = upgrade_command(CVEFinding(**known), target)
            except Exception:  # noqa: BLE001
                cmd = ""
            action = (f"Upgrade {name} ({eco}) from {installed} to {target} or later -- fixes "
                      f"{len(ids) - len(unfixed)} of {len(ids)} known vulnerabilit{'y' if len(ids) == 1 else 'ies'} "
                      f"({', '.join(ids[:6])}{'…' if len(ids) > 6 else ''}).")
            if unfixed:
                action += (f" No fix exists yet for {', '.join(unfixed)}: apply the advisory's workaround "
                           f"or replace/sandbox {name}.")
        else:
            action = (f"{name}@{installed} ({eco}) has {len(ids)} vulnerabilit{'y' if len(ids) == 1 else 'ies'} with no "
                      f"published fix ({', '.join(ids[:6])}): apply the advisories' workarounds, restrict the input "
                      f"reaching it, or replace the dependency.")
        reach = {i.get("reachability") for i in items}
        if "vulnerable_symbol_used" in reach:
            action += " The code calls a function the advisory names as vulnerable -- fix this first."
        elif all(i.get("dev") for i in items):
            action += " Dev/test-only dependency (not in production builds)."
        step = RemediationStep(action=action, severity=worst, finding_ids=ids,
                               finding_titles=[f"{i.get('id')} {i.get('summary', '')}".strip()[:160] for i in items],
                               category=items[0].get("category", ""), affected_count=len(items),
                               command=cmd, locations=locs[:8])
        steps.append(step)
        handled.update(id(i) for i in items)
    return steps, handled


def build_remediation_plan(findings: List[Dict[str, Any]], max_steps: int = 40) -> RemediationPlan:
    """Group findings by (normalized) remediation action, rank by worst
    severity + how many findings each action resolves, and return a
    prioritized plan. Findings with no remediation text are skipped (there's
    nothing actionable to show); dismissed AI findings (ai_dismissed=True)
    are excluded since the report already flags them as likely noise."""
    groups: Dict[str, RemediationStep] = {}
    package_steps, handled = _package_upgrade_steps(findings)
    for step in package_steps:
        groups[f"pkg::{id(step)}"] = step

    for finding in findings:
        if finding.get("ai_dismissed") or id(finding) in handled:
            continue
        action = _extract_action(finding)
        if not action:
            continue
        key = _normalize_action(action)
        severity = _finding_severity(finding)
        title = _finding_title(finding)
        category = finding.get("category", "")
        finding_id = finding.get("id", "")

        step = groups.get(key)
        if step is None:
            step = RemediationStep(action=action, severity=severity, category=category)
            groups[key] = step
        # Keep the worst severity seen across grouped findings.
        if SEVERITY_RANK.get(severity, 5) < SEVERITY_RANK.get(step.severity, 5):
            step.severity = severity
        if finding_id and finding_id not in step.finding_ids:
            step.finding_ids.append(finding_id)
        if title not in step.finding_titles:
            step.finding_titles.append(title)
        evidence = finding.get("evidence")
        loc = evidence.split("  ")[0].strip() if isinstance(evidence, str) else ""
        if loc and loc not in step.locations and len(step.locations) < 12:
            step.locations.append(loc)
        step.affected_count += 1

    steps = list(groups.values())
    # worst first; among equals, steps that resolve the most findings first
    steps.sort(key=lambda s: (SEVERITY_RANK.get(s.severity, 5), -s.affected_count))
    steps = steps[:max_steps]

    total_covered = sum(s.affected_count for s in steps)
    sev_counts: Dict[str, int] = defaultdict(int)
    for s in steps:
        sev_counts[s.severity] += 1

    if not steps:
        summary = "No actionable remediation steps were generated for this scan."
    else:
        parts = [f"{sev_counts[s]} {s.lower()}" for s in ("CRITICAL", "HIGH", "MEDIUM", "LOW")
                if sev_counts.get(s)]
        summary = (
            f"{len(steps)} distinct remediation action(s) covering {total_covered} finding(s)"
            + (f" ({', '.join(parts)}-priority)" if parts else "") + "."
        )

    return RemediationPlan(steps=steps, summary=summary, total_findings_covered=total_covered)
