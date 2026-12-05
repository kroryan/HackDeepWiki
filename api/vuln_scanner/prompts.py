"""LLM prompts for vulnerability impact analysis.

The analyzer asks the model to produce a strict JSON array (one object per
CVE in the batch) so the result is machine-parseable. Every prompt is built
to degrade gracefully: if the model ignores the format, ``llm_analyzer``
falls back to deterministic defaults so the report is never broken.
"""

from __future__ import annotations

from typing import List

from api.vuln_scanner.models import CVEFinding

# Map wiki language code -> a human language name the model understands. Falls
# back to English for anything unmapped (matches the wiki's own behaviour).
_LANG_NAMES = {
    "en": "English", "es": "Spanish", "fr": "French", "de": "German",
    "pt": "Portuguese", "it": "Italian", "ja": "Japanese", "zh": "Chinese",
    "zh-CN": "Chinese (Simplified)", "ko": "Korean", "ru": "Russian",
    "ar": "Arabic", "hi": "Hindi", "nl": "Dutch", "pl": "Polish",
    "tr": "Turkish", "id": "Indonesian", "vi": "Vietnamese",
    "uk": "Ukrainian", "cs": "Czech", "sv": "Swedish",
}


def language_name(code: str) -> str:
    return _LANG_NAMES.get((code or "en").strip(), "English")


SYSTEM_PROMPT = (
    "You are a senior application security engineer. You analyse known CVEs "
    "in the context of a SPECIFIC codebase and judge how each vulnerability "
    "actually affects THAT application (not the generic advisory text). You "
    "ground every claim in the code evidence you are given (file:line), you "
    "are precise and concrete, and you never invent files, functions or "
    "versions. If you cannot tell whether a vulnerable code path is reachable, "
    "say so explicitly and say what to check. You always answer as a single "
    "valid JSON array and nothing else."
)


def _evidence_block(f: CVEFinding, limit: int = 10) -> str:
    ev = f.usage_evidence or []
    if not ev:
        return "  (no import of this package found in the scanned source)"
    lines = []
    for h in ev[:limit]:
        tag = {"symbol": f"VULNERABLE SYMBOL {h.get('symbol', '')}", "use": "use", "import": "import"}.get(h.get("kind"), h.get("kind"))
        lines.append(f"  - {h.get('file')}:{h.get('line')} [{tag}] {h.get('code')}")
    return "\n".join(lines)


def build_analysis_prompt(
    findings: List[CVEFinding],
    app_context: str,
    language: str,
) -> str:
    """Build the user prompt for one batch of findings."""
    from api.vuln_scanner.cvss import describe_vector
    from api.vuln_scanner.evidence import REACHABILITY_TEXT

    lang = language_name(language)
    blocks: List[str] = []
    for f in findings:
        refs = "\n".join(f"  - {r}" for r in f.references[:6]) or "  (none)"
        details = (f.details or "").strip()
        if len(details) > 1500:
            details = details[:1500] + " …"
        dep_kind = ("direct dependency" if f.direct else "transitive dependency (pulled in by another package)") \
            + (", DEV/TEST-ONLY (not shipped in production builds)" if f.dev else ", runtime")
        block = (
            f"### {f.id}" + (f" (aliases: {', '.join(f.aliases[:4])})" if f.aliases else "") + "\n"
            f"- Package: {f.package_name}@{f.installed_version} "
            f"({f.package_ecosystem}, {dep_kind}, area={f.category})\n"
            f"- Severity: {f.severity}"
            + (f" (CVSS {f.cvss_score})" if f.cvss_score is not None else "")
            + (f" vector {f.cvss_vector} = {describe_vector(f.cvss_vector)}" if f.cvss_vector else "") + "\n"
            + (f"- Fixed in: {f.fixed_version}\n" if f.fixed_version else "- Fixed in: (no fix published yet)\n")
            + (f"- Upgrade command for this repo: {f.upgrade_command}\n" if f.upgrade_command else "")
            + (f"- CWE: {', '.join(f.cwe_ids)}\n" if f.cwe_ids else "")
            + f"- Summary: {f.summary or '(none)'}\n"
            + (f"- Advisory details: {details}\n" if details else "")
            + (f"- Vulnerable functions/types named by the advisory: {', '.join(f.vulnerable_symbols)}\n" if f.vulnerable_symbols else "")
            + f"- Static reachability: {f.reachability} -- {REACHABILITY_TEXT.get(f.reachability, '')}\n"
            f"- Code evidence (file:line):\n{_evidence_block(f)}\n"
            f"- Declared in: {', '.join(f.source_files[:4]) or '(unknown)'}\n"
            f"- References:\n{refs}\n"
        )
        blocks.append(block)

    findings_block = "\n".join(blocks)
    ids = ", ".join(f.id for f in findings)

    return f"""You are auditing the codebase described below for the impact of {len(findings)} known vulnerability/vulnerabilities: {ids}.

## Application context
{app_context}

## Vulnerabilities to analyse
{findings_block}

## Task
For EACH vulnerability above, produce an analysis tailored to THIS application, grounded in the code evidence and source snippets:
- reachability: your verdict on whether the vulnerable code path is reachable in THIS app -- start with exactly one of "Reachable", "Likely reachable", "Unlikely", "Not reachable", "Unknown" followed by the reasoning, citing file:line evidence (e.g. "Likely reachable: src/api/upload.py:42 passes the request body to yaml.load()"). Dev/test-only and not-imported transitive dependencies are rarely reachable in production -- say so, but mention build/CI exposure if relevant.
- impact: what an attacker concretely gets in THIS app (data, code execution, DoS, auth bypass...) given where and how the package is used.
- exploitability: concrete description of how an attacker would abuse it here: entry point (HTTP route, file upload, CLI arg, message queue...), required access, user interaction, configuration needed.
- exploit_vector: ONE short line naming the attack path and prerequisites (e.g. "Remote, unauthenticated, via POST /api/upload").
- exploit_plan: a NUMBERED, step-by-step sequence (recon -> trigger -> impact) referencing the actual files/routes from the evidence, for validating the issue in an authorised test.
- remediation: an ordered fix: (1) the exact upgrade (use the given upgrade command; mention breaking changes to watch for if the major version changes), (2) a code-level fix or safer API usage at the cited file:line if the code uses the vulnerable function (e.g. "replace yaml.load(x) with yaml.safe_load(x) in src/a.py:42"), (3) an interim mitigation/workaround if no fix exists or upgrade is not immediately possible (input validation, config flag, WAF rule, removing the dependency).
- verification: how to confirm the fix worked: the command to check the resolved version (npm ls / pip show / go list -m / mvn dependency:tree), and a regression test or request to replay.
- priority: integer 1-5 (5 = fix immediately) from severity AND real reachability/exploitability in this app (lower it for unreachable or dev-only code, raise it for reachable network-facing code).

## Output format
Respond with ONLY a JSON array (no markdown fences, no prose). One object per vulnerability, in the same order, each with exactly these string fields and an integer priority:
[
  {{"id": "{findings[0].id if findings else ''}", "reachability": "...", "impact": "...", "exploitability": "...", "exploit_vector": "...", "exploit_plan": "1. ...\\n2. ...\\n3. ...", "remediation": "1. ...\\n2. ...", "verification": "...", "priority": 4}}
]

Write all text fields in {lang} (keep commands, file paths, code and identifiers as they are). Keep reachability/impact/exploitability 2-5 sentences; exploit_vector a single short line; exploit_plan and remediation numbered lists.
"""


def build_stack_summary(deps) -> str:
    """Produce a short human-readable description of the detected tech stack
    to give the model application context."""
    ecosystems = sorted({d.ecosystem for d in deps})
    eco_names = {
        "npm": "JavaScript/TypeScript (npm)", "PyPI": "Python",
        "Go": "Go", "crates.io": "Rust", "Maven": "Java/JVM (Maven)",
        "RubyGems": "Ruby", "Packagist": "PHP", "NuGet": ".NET (C#)",
    }
    parts = [eco_names.get(e, e) for e in ecosystems]
    stack = ", ".join(parts) if parts else "unknown"

    # surface notable frameworks
    notable = []
    names = {d.name.lower() for d in deps}
    framework_signals = {
        "react": "React (frontend)", "vue": "Vue (frontend)",
        "angular": "Angular (frontend)", "svelte": "Svelte (frontend)",
        "next": "Next.js", "express": "Express (backend)", "koa": "Koa (backend)",
        "fastify": "Fastify (backend)", "nestjs": "NestJS (backend)",
        "django": "Django (backend)", "flask": "Flask (backend)",
        "fastapi": "FastAPI (backend)", "rails": "Ruby on Rails",
        "spring-boot": "Spring Boot (backend)", "gin": "Gin (backend)",
        "actix-web": "Actix web (backend)", "axum": "Axum (backend)",
        "laravel": "Laravel (backend)", "grpc": "gRPC",
    }
    for key, label in framework_signals.items():
        if any(key in n for n in names):
            notable.append(label)
    notable_str = ("Notable frameworks detected: " + ", ".join(notable) + ".") if notable else ""

    client = sum(1 for d in deps if d.category == "client")
    server = sum(1 for d in deps if d.category == "server")
    arch = []
    if client:
        arch.append("client-side code")
    if server:
        arch.append("server-side code")
    arch_str = f"Appears to have {' and '.join(arch)}." if arch else ""

    bits = [f"Primary ecosystems: {stack}."]
    if notable_str:
        bits.append(notable_str)
    if arch_str:
        bits.append(arch_str)
    bits.append(f"{len(deps)} dependencies were scanned.")
    return " ".join(bits)