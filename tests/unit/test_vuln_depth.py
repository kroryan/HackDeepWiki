"""Offline tests for the deeper dependency-vulnerability analysis: CVSS
scoring, lockfile coverage, code evidence / reachability, upgrade commands,
the per-package remediation plan, and the code-scan (semgrep/gitleaks) parsers."""

import json

import pytest

from api.vuln_common.remediation import build_remediation_plan
from api.vuln_scanner import dep_parser, osv_client
from api.vuln_scanner.cvss import base_score_v3, describe_vector
from api.vuln_scanner.evidence import assess_reachability, collect_evidence, upgrade_command
from api.vuln_scanner.llm_analyzer import _apply_defaults, _merge_llm_result, _read_usage_snippets
from api.vuln_scanner.models import CVEFinding, Dependency


@pytest.mark.parametrize("vector,score", [
    ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", 9.8),
    ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:C/C:H/I:H/A:H", 10.0),
    ("CVSS:3.1/AV:N/AC:L/PR:N/UI:R/S:C/C:L/I:L/A:N", 6.1),
    ("CVSS:3.1/AV:N/AC:H/PR:N/UI:N/S:U/C:H/I:N/A:N", 5.9),
    ("CVSS:3.1/AV:L/AC:L/PR:L/UI:N/S:U/C:H/I:H/A:H", 7.8),
    ("CVSS:3.0/AV:N/AC:L/PR:L/UI:N/S:C/C:L/I:L/A:N", 6.4),
    ("CVSS:3.1/AV:P/AC:H/PR:H/UI:R/S:U/C:L/I:N/A:N", 1.6),
    ("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:N/I:N/A:N", 0.0),
])
def test_cvss_v3_base_score(vector, score):
    assert base_score_v3(vector) == score


def test_cvss_rejects_v4_and_garbage():
    assert base_score_v3("CVSS:4.0/AV:N/AC:L/AT:N/PR:N/UI:N/VC:H/VI:H/VA:H/SC:N/SI:N/SA:N") is None
    assert base_score_v3("not a vector") is None
    assert "network" in describe_vector("CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H")


def test_osv_severity_from_vector_only_record():
    rec = {"id": "PYSEC-1", "severity": [{"type": "CVSS_V3", "score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}]}
    assert osv_client._extract_severity(rec) == ("CRITICAL", 9.8)


def test_osv_vulnerable_symbols():
    dep = Dependency(name="golang.org/x/net", version="v0.1.0", ecosystem="Go")
    rec = {"summary": "Crash in `html.Parse`", "details": "Calling `Tokenizer.Next()` on `true` input",
           "affected": [{"ecosystem_specific": {"imports": [{"path": "golang.org/x/net/html", "symbols": ["Parse", "Tokenizer.Next"]}]}}]}
    syms = osv_client._extract_vulnerable_symbols(rec, dep)
    assert syms[:2] == ["Parse", "Tokenizer.Next"]
    assert "html.Parse" in syms and "true" not in syms


def test_lockfiles_nested_versions_direct_and_dev(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({"dependencies": {"lodash": "^4.17.0"}}))
    (tmp_path / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": {
        "": {}, "node_modules/lodash": {"version": "4.17.21"},
        "node_modules/foo": {"version": "1.0.0", "optional": True},
        "node_modules/foo/node_modules/lodash": {"version": "4.17.4"}}}))
    (tmp_path / "requirements-dev.txt").write_text("pytest==7.0.0\n")
    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / "go.mod").write_text("module x\nrequire (\n github.com/a/b v1.2.3\n golang.org/x/net v0.1.0 // indirect\n)\n")
    (tmp_path / "pnpm-lock.yaml").write_text(
        "lockfileVersion: '9.0'\n\npackages:\n\n  '@babel/core@7.20.0':\n    resolution: {}\n\n  minimist@1.2.5:\n    resolution: {}\n")
    deps = {(d.ecosystem, d.name, d.version): d for d in dep_parser.parse_dependencies(str(tmp_path))}
    assert deps[("npm", "lodash", "4.17.21")].direct
    nested = deps[("npm", "lodash", "4.17.4")]
    assert not nested.direct  # the vulnerable nested copy is no longer hidden
    assert not deps[("npm", "foo", "1.0.0")].dev  # optional != dev
    assert deps[("PyPI", "pytest", "7.0.0")].dev
    assert deps[("Go", "github.com/a/b", "v1.2.3")].direct
    assert not deps[("Go", "golang.org/x/net", "v0.1.0")].direct
    assert ("npm", "@babel/core", "7.20.0") in deps and ("npm", "minimist", "1.2.5") in deps


def test_usage_matching_import_names():
    assert dep_parser._matches_usage("PyYAML", "PyPI", "yaml", "a.py")
    assert dep_parser._matches_usage("beautifulsoup4", "PyPI", "bs4.element", "a.py")
    assert dep_parser._matches_usage("serde-json", "crates.io", "serde_json::Value", "a.rs")
    assert dep_parser._matches_usage("serde", "crates.io", "serde::Deserialize", "a.rs")
    assert dep_parser._matches_usage("com.fasterxml.jackson.core:jackson-databind", "Maven",
                                     "com.fasterxml.jackson.core.JsonParser", "A.java")
    assert not dep_parser._matches_usage("serde", "crates.io", "serde_json::Value", "a.rs")


def _finding(**kw):
    base = dict(id="GHSA-x", package_name="lodash", package_ecosystem="npm", installed_version="4.17.4",
                fixed_version="4.17.21", severity="HIGH", source_files=["package.json"])
    base.update(kw)
    return CVEFinding(**base)


def test_evidence_and_reachability(tmp_path):
    (tmp_path / "a.js").write_text(
        "const _ = require('lodash');\nconst { template: tpl } = require('lodash');\n"
        "// _.template in a comment\nmodule.exports = (s) => tpl(s)() + _.merge({}, s);\n")
    (tmp_path / "b.py").write_text("import yaml\nfrom yaml import load as l\n\ndata = yaml.load(x)\nl(y)\n")
    f = _finding(usage_files=["a.js"], vulnerable_symbols=["_.merge"])
    f.usage_evidence = collect_evidence(str(tmp_path), f)
    assert f.usage_evidence[0]["kind"] == "symbol" and f.usage_evidence[0]["line"] == 4
    assert all(h["line"] != 3 for h in f.usage_evidence)  # comments are not evidence
    assert assess_reachability(f) == "vulnerable_symbol_used"

    g = _finding(package_name="PyYAML", package_ecosystem="PyPI", usage_files=["b.py"], vulnerable_symbols=["full_load"])
    g.usage_evidence = collect_evidence(str(tmp_path), g)
    kinds = {(h["line"], h["kind"]) for h in g.usage_evidence}
    assert (1, "import") in kinds and (4, "use") in kinds and (5, "use") in kinds
    assert assess_reachability(g) == "imported_symbol_not_seen"

    h = _finding(usage_files=[])
    assert assess_reachability(h) == "not_imported"
    snippet = _read_usage_snippets(str(tmp_path), f)
    assert "    4| module.exports" in snippet


@pytest.mark.parametrize("kw,expected", [
    (dict(), "npm install lodash@^4.17.21"),
    (dict(dev=True, source_files=["package.json", "yarn.lock"]), "yarn add -D lodash@^4.17.21"),
    (dict(direct=False, source_files=["package-lock.json"]), '"overrides": {"lodash": "4.17.21"}'),
    (dict(package_name="jinja2", package_ecosystem="PyPI", source_files=["poetry.lock", "pyproject.toml"]),
     'poetry add "jinja2>=4.17.21"'),
    (dict(package_name="golang.org/x/net", package_ecosystem="Go", source_files=["go.mod"]),
     "go get golang.org/x/net@v4.17.21 && go mod tidy"),
    (dict(package_name="g.h:art", package_ecosystem="Maven", source_files=["pom.xml"]), "<version>4.17.21</version>"),
])
def test_upgrade_commands(kw, expected):
    assert expected in upgrade_command(_finding(**kw))


def test_remediation_plan_one_step_per_package_with_highest_fix():
    findings = [
        _finding(id="A", fixed_version="4.17.12", severity="MEDIUM").to_dict(),
        _finding(id="B", fixed_version="4.17.21", severity="CRITICAL", reachability="vulnerable_symbol_used",
                 usage_evidence=[{"file": "a.js", "line": 4, "code": "x", "kind": "symbol"}]).to_dict(),
        _finding(id="C", fixed_version=None, severity="LOW").to_dict(),
        {"id": "semgrep-x", "severity": "HIGH", "remediation": "Escape output", "evidence": "a.js:9  res.send(x)"},
    ]
    plan = build_remediation_plan(findings)
    pkg = [s for s in plan.steps if s.finding_ids == ["A", "B", "C"]]
    assert len(pkg) == 1
    step = pkg[0]
    assert step.severity == "CRITICAL" and "4.17.21" in step.action and "No fix exists yet for C" in step.action
    assert step.command == "npm install lodash@^4.17.21" and step.locations == ["a.js:4"]
    code = [s for s in plan.steps if s.finding_ids == ["semgrep-x"]][0]
    assert code.locations == ["a.js:9"]
    assert plan.steps[0] is step  # worst severity first


def test_llm_merge_and_defaults():
    f = _finding(cvss_vector="CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H", reachability="not_imported", dev=True)
    _apply_defaults([f])
    assert f.upgrade_command and "Network" in f.ai_exploit_vector and "npm ls lodash" in f.ai_verification
    assert f.ai_priority == 3  # HIGH(4) lowered: dev-only and not imported
    n = _merge_llm_result([f], [{"id": "GHSA-x", "impact": "i", "reachability": "Unlikely: dev only",
                                  "verification": "npm ls", "priority": "2"}])
    assert n == 1 and f.ai_reachability.startswith("Unlikely") and f.ai_verification == "npm ls" and f.ai_priority == 2


def test_semgrep_and_gitleaks_parsing(monkeypatch, tmp_path):
    from api.web_vuln_scanner import docker_tools

    result = {"results": [
        {"check_id": "python.lang.security.audit.eval-detected", "path": "/repo/app.py", "start": {"line": 3},
         "extra": {"message": "Detected eval", "severity": "ERROR", "lines": "eval(x)", "fix": "ast.literal_eval(x)",
                   "metadata": {"cwe": ["CWE-95"], "impact": "HIGH", "confidence": "HIGH", "references": ["r"]}}},
        {"check_id": "p.secrets.eval-detected", "path": "/repo/app.py", "start": {"line": 3},
         "extra": {"message": "dup", "severity": "ERROR", "metadata": {}}},
    ]}
    monkeypatch.setattr(docker_tools, "_run_tool_with_mount", lambda *a, **k: json.dumps(result))
    out = docker_tools.run_semgrep(str(tmp_path))
    assert len(out) == 1
    f = out[0]
    assert f.severity == "CRITICAL" and f.url == "app.py" and "eval(x)" in f.evidence and "ast.literal_eval" in f.remediation
    assert f.id == docker_tools.run_semgrep(str(tmp_path))[0].id  # stable across runs

    (tmp_path / ".git").mkdir()
    calls = []

    def fake_report(_bin, _dir, args, _timeout):
        calls.append(args)
        leak = {"RuleID": "aws-access-token", "File": "cfg.py", "StartLine": 2, "Secret": "REDACTED"}
        return [dict(leak, File="/repo/cfg.py")] if "--no-git" in args else [dict(leak), dict(leak, File="old.env", Commit="abcdef1234567890", Date="2024-01-02T00:00:00Z")]
    monkeypatch.setattr(docker_tools.shutil, "which", lambda _n: "/usr/bin/docker")
    monkeypatch.setattr(docker_tools, "_gitleaks_report", fake_report)
    leaks = docker_tools.run_gitleaks(str(tmp_path))
    assert len(calls) == 2 and len(leaks) == 2
    hist = [x for x in leaks if "history" in x.title][0]
    assert "abcdef123456" in hist.evidence and "Revoke/rotate" in hist.remediation


def test_code_scan_runs_even_without_dependency_manifests(monkeypatch, tmp_path):
    import asyncio

    from api.vuln_scanner.orchestrator import run_vuln_scan
    from api.web_vuln_scanner import docker_tools
    from api.web_vuln_scanner.models import WebFinding

    (tmp_path / "app.py").write_text("eval(input())\n")

    async def fake_toolkit(repo_dir, on_progress=None):
        return [WebFinding(id="semgrep-eval-1", category="exposure", severity="HIGH", title="eval",
                           evidence="app.py:1", remediation="Do not eval input")]
    monkeypatch.setattr(docker_tools, "run_code_scan_toolkit", fake_toolkit)
    common = dict(repo_dir=str(tmp_path), repo_url="x", repo_type="local", owner="o", repo="r", language="en",
                  provider="ollama", model=None, api_key=None, api_endpoint=None, run_llm=False)
    without = asyncio.run(run_vuln_scan(**common))
    assert without.code_scan_findings == [] and not without.code_scan_ran
    report = asyncio.run(run_vuln_scan(**common, enable_code_scan=True))
    assert report.code_scan_ran and report.code_scan_findings[0]["id"] == "semgrep-eval-1"
    assert report.remediation_plan["steps"][0]["locations"] == ["app.py:1"]
