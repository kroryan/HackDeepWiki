"""Code evidence for dependency findings: where (file:line) a vulnerable
package is imported, which of its names the code binds, where those names
are used, and whether the functions the advisory calls vulnerable appear.

This is what lets the report (and the LLM) reason about reachability from the
actual code instead of from "the package is in package.json":

    vulnerable_symbol_used     a function/type the advisory names is called/referenced
    imported                   the package is imported; the advisory names no specific symbol
    imported_symbol_not_seen   imported, but none of the advisory's vulnerable symbols appear
    not_imported               no source file imports it (transitive, tooling-only or unused)
    unknown                    ecosystem whose imports we can't map to packages (Maven, NuGet)

It is static and best-effort (dynamic imports, re-exports and reflection are
invisible), so the verdict is phrased as evidence, never as proof.

Also builds the exact upgrade command for each ecosystem / package manager.
"""

from __future__ import annotations

import os
import re
from typing import Dict, Iterable, List, Optional, Set, Tuple

from api.vuln_scanner.models import CVEFinding

MAX_EVIDENCE = 24
_MAX_FILE = 512 * 1024

# PyPI distribution name -> import name(s) where they differ.
PYPI_IMPORT_NAMES: Dict[str, List[str]] = {
    "pyyaml": ["yaml"], "pillow": ["PIL"], "beautifulsoup4": ["bs4"], "scikit-learn": ["sklearn"],
    "scikit-image": ["skimage"], "python-dateutil": ["dateutil"], "opencv-python": ["cv2"],
    "opencv-python-headless": ["cv2"], "opencv-contrib-python": ["cv2"], "protobuf": ["google.protobuf"],
    "pycryptodome": ["Crypto"], "pycryptodomex": ["Cryptodome"], "pyjwt": ["jwt"], "python-jose": ["jose"],
    "pyopenssl": ["OpenSSL"], "python-multipart": ["multipart", "python_multipart"], "msgpack-python": ["msgpack"],
    "python-dotenv": ["dotenv"], "attrs": ["attr", "attrs"], "setuptools": ["setuptools", "pkg_resources"],
    "google-cloud-storage": ["google.cloud.storage"], "grpcio": ["grpc"], "pymysql": ["pymysql"],
    "mysqlclient": ["MySQLdb"], "psycopg2-binary": ["psycopg2"], "psycopg2": ["psycopg2"],
    "pyzmq": ["zmq"], "pywin32": ["win32api", "win32con"], "ruamel.yaml": ["ruamel.yaml"],
    "markdown": ["markdown"], "jinja2": ["jinja2"], "markupsafe": ["markupsafe"], "django-cors-headers": ["corsheaders"],
    "djangorestframework": ["rest_framework"], "python-ldap": ["ldap"], "pysaml2": ["saml2"], "lxml": ["lxml"],
    "gitpython": ["git"], "pygithub": ["github"], "python-gitlab": ["gitlab"], "websocket-client": ["websocket"],
    "typing-extensions": ["typing_extensions"], "importlib-metadata": ["importlib_metadata"],
}

_SOURCE_EXTS: Dict[str, Set[str]] = {
    "npm": {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"},
    "PyPI": {".py"},
    "Go": {".go"},
    "crates.io": {".rs"},
    "RubyGems": {".rb", ".erb"},
    "Packagist": {".php"},
    "Maven": {".java", ".kt", ".scala", ".groovy"},
    "NuGet": {".cs", ".fs", ".vb"},
}


def _python_modules(dep_name: str) -> List[str]:
    n = dep_name.lower()
    mods = list(PYPI_IMPORT_NAMES.get(n, []))
    mods.append(n.replace("-", "_"))
    if "." in n:
        mods.append(n)
    return list(dict.fromkeys(mods))


def _import_lines(ecosystem: str, dep_name: str, text: str) -> List[Tuple[int, str, Set[str]]]:
    """(line_no, code, names bound by the import) for every line that imports ``dep_name``."""
    out: List[Tuple[int, str, Set[str]]] = []
    lines = text.splitlines()
    if ecosystem == "npm":
        pkg = re.escape(dep_name)
        spec = rf"""['"]{pkg}(?:/[^'"]*)?['"]"""
        import_re = re.compile(rf"""\bimport\s+(?:type\s+)?([^;'"]*?)\s*from\s*{spec}|\bimport\s*\(\s*{spec}\s*\)|\bimport\s+{spec}""")
        require_re = re.compile(rf"""(?:(?:const|let|var)\s+([^=]+?)\s*=\s*)?require\s*\(\s*{spec}\s*\)""")
        for i, line in enumerate(lines, 1):
            m = import_re.search(line) or require_re.search(line)
            if not m:
                continue
            names: Set[str] = set()
            clause = m.group(1) or ""
            for part in re.split(r"[,{}]", clause):
                part = part.strip()
                if not part or part == "*":
                    continue
                part = re.sub(r"^\*\s+as\s+", "", part)
                if ":" in part:  # const { a: b } = require()
                    part = part.split(":")[-1].strip()
                if " as " in part:
                    part = part.split(" as ")[-1].strip()
                if re.fullmatch(r"[A-Za-z_$][\w$]*", part):
                    names.add(part)
            out.append((i, line.strip(), names))
    elif ecosystem == "PyPI":
        mods = _python_modules(dep_name)
        mod_re = "|".join(re.escape(m) for m in mods)
        imp = re.compile(r"^\s*import\s+(.+)$")
        frm = re.compile(rf"^\s*from\s+((?:{mod_re})(?:\.[\w.]+)?)\s+import\s+(.+)$", re.I)
        for i, line in enumerate(lines, 1):
            m = frm.match(line)
            if m:
                names = set()
                for part in m.group(2).strip("()\\ ").split(","):
                    part = part.strip()
                    if part and part != "*":
                        names.add(part.split(" as ")[-1].strip())
                out.append((i, line.strip(), names))
                continue
            m = imp.match(line)
            if m:
                names = set()
                hit = False
                for part in m.group(1).split(","):
                    part = part.strip()
                    target = part.split(" as ")[0].strip()
                    if any(target.lower() == md.lower() or target.lower().startswith(md.lower() + ".") for md in mods):
                        hit = True
                        names.add(part.split(" as ")[-1].strip() if " as " in part else target)
                if hit:
                    out.append((i, line.strip(), names))
    elif ecosystem == "Go":
        pat = re.compile(rf"""(?:^|\s)(\w+\s+)?"{re.escape(dep_name)}(/[^"]*)?\"""")
        for i, line in enumerate(lines, 1):
            m = pat.search(line)
            if m and ("import" in line or line.startswith(("\t", " ")) or line.strip().startswith('"')):
                alias = (m.group(1) or "").strip()
                path = dep_name + (m.group(2) or "")
                names = {alias or path.rsplit("/", 1)[-1].split(".")[0]}
                out.append((i, line.strip(), names))
    elif ecosystem == "crates.io":
        crate = dep_name.replace("-", "_")
        pat = re.compile(rf"\b(?:use|extern\s+crate)\s+(?:::)?{re.escape(crate)}\b")
        for i, line in enumerate(lines, 1):
            if pat.search(line) or re.search(rf"\b{re.escape(crate)}::", line):
                out.append((i, line.strip(), {crate}))
    elif ecosystem == "RubyGems":
        pat = re.compile(rf"""\brequire\s*\(?\s*['"]{re.escape(dep_name)}(?:/[^'"]*)?['"]""")
        for i, line in enumerate(lines, 1):
            if pat.search(line):
                out.append((i, line.strip(), set()))
    elif ecosystem == "Packagist":
        # composer vendor/package -> PHP namespace is usually Vendor\Package (case-insensitive)
        parts = [re.sub(r"[-_]", "", p) for p in dep_name.split("/")]
        ns = r"\\\\?".join(re.escape(p) for p in parts)
        pat = re.compile(rf"\buse\s+\\?{ns}", re.I)
        for i, line in enumerate(lines, 1):
            if pat.search(line.replace("-", "").replace("_", "")):
                out.append((i, line.strip(), set()))
    elif ecosystem == "Maven":
        group = dep_name.split(":")[0]
        if group.count(".") >= 1:
            pat = re.compile(rf"^\s*import\s+(?:static\s+)?{re.escape(group)}\.")
            for i, line in enumerate(lines, 1):
                if pat.search(line):
                    out.append((i, line.strip(), set()))
    elif ecosystem == "NuGet":
        pat = re.compile(rf"^\s*using\s+{re.escape(dep_name)}\b")
        for i, line in enumerate(lines, 1):
            if pat.search(line):
                out.append((i, line.strip(), set()))
    return out


def _symbol_patterns(symbols: Iterable[str]) -> List[Tuple[str, "re.Pattern"]]:
    pats = []
    for sym in symbols:
        last = re.split(r"\.|::|#", sym)[-1]
        if len(last) < 3:
            continue
        # a call (`name(`) or an attribute access (`.name`), not the bare word in prose/strings
        pats.append((sym, re.compile(rf"(?:\.{re.escape(last)}\b|(?<![\w$.]){re.escape(last)}\s*\()")))
    return pats


def _iter_files(repo_dir: str, rel_paths: Iterable[str]):
    for rel in rel_paths:
        full = os.path.join(repo_dir, rel)
        try:
            if not os.path.isfile(full) or os.path.getsize(full) > _MAX_FILE:
                continue
            with open(full, "r", encoding="utf-8", errors="replace") as fh:
                yield rel, fh.read()
        except OSError:
            continue


def collect_evidence(repo_dir: str, finding: CVEFinding,
                     extra_files: Optional[List[str]] = None) -> List[Dict]:
    """file:line evidence for one finding, most telling first (vulnerable
    symbol use > use of an imported name > the import itself)."""
    eco = finding.package_ecosystem
    files = list(dict.fromkeys((finding.usage_files or []) + (extra_files or [])))
    sym_pats = _symbol_patterns(finding.vulnerable_symbols)
    hits: List[Dict] = []
    for rel, text in _iter_files(repo_dir, files):
        imports = _import_lines(eco, finding.package_name, text)
        if not imports and eco not in ("Maven", "NuGet"):
            continue
        import_lines = {ln for ln, _, _ in imports}
        bound: Set[str] = set()
        for ln, code, names in imports:
            hits.append({"file": rel, "line": ln, "code": code[:200], "kind": "import"})
            bound |= names
        bound_re = (re.compile(r"(?<![\w$.])(" + "|".join(re.escape(b) for b in sorted(bound, key=len, reverse=True)) + r")\s*(?:\(|\.|\[|`)")
                    if bound else None)
        for i, line in enumerate(text.splitlines(), 1):
            if i in import_lines:
                continue
            stripped = line.strip()
            if not stripped or stripped.startswith(("#", "//", "*", "/*")):
                continue
            sym = next((s for s, p in sym_pats if p.search(line)), None)
            if sym and (bound_re is None or bound_re.search(line) or "." not in sym):
                hits.append({"file": rel, "line": i, "code": stripped[:200], "kind": "symbol", "symbol": sym})
            elif bound_re is not None and bound_re.search(line):
                hits.append({"file": rel, "line": i, "code": stripped[:200], "kind": "use"})
    order = {"symbol": 0, "use": 1, "import": 2}
    hits.sort(key=lambda h: (order.get(h["kind"], 3), h["file"], h["line"]))
    # keep variety: at most 6 hits per file
    per_file: Dict[str, int] = {}
    out = []
    for h in hits:
        if per_file.get(h["file"], 0) >= 6:
            continue
        per_file[h["file"]] = per_file.get(h["file"], 0) + 1
        out.append(h)
        if len(out) >= MAX_EVIDENCE:
            break
    return out


def assess_reachability(finding: CVEFinding) -> str:
    eco = finding.package_ecosystem
    ev = finding.usage_evidence or []
    if any(h.get("kind") == "symbol" for h in ev):
        return "vulnerable_symbol_used"
    if eco in ("Maven", "NuGet") and not ev:
        return "unknown"
    if not ev and not finding.usage_files:
        return "not_imported"
    if finding.vulnerable_symbols:
        return "imported_symbol_not_seen"
    return "imported"


REACHABILITY_TEXT = {
    "vulnerable_symbol_used": "a function/type named in the advisory is used in this code",
    "imported": "the package is imported by this code (the advisory names no specific function)",
    "imported_symbol_not_seen": "the package is imported, but none of the functions the advisory names appear in the code",
    "not_imported": "no source file imports it directly (transitive, build-tool or unused dependency)",
    "unknown": "imports for this ecosystem cannot be mapped to the package statically",
}


# ---------------------------------------------------------------------------
# Upgrade commands
# ---------------------------------------------------------------------------

def _has(files: Iterable[str], *names: str) -> bool:
    return any(os.path.basename(f).lower() in names for f in files)


def upgrade_command(finding: CVEFinding, target: Optional[str] = None) -> str:
    """The exact command (or manifest edit) that moves the package to ``target``
    (defaults to the finding's fixed version), for the package manager the
    repo actually uses."""
    target = target or finding.fixed_version
    name, eco, src = finding.package_name, finding.package_ecosystem, finding.source_files or []
    if not target:
        return ""
    t = target.lstrip("v") if eco != "Go" else (target if target.startswith("v") else "v" + target)
    dev = finding.dev
    if eco == "npm":
        if not finding.direct:
            return (f'npm: add "overrides": {{"{name}": "{t}"}} to package.json (yarn: "resolutions", '
                    f'pnpm: "pnpm.overrides"), or upgrade the package that depends on it; then reinstall and '
                    f'check with `npm ls {name}`')
        if _has(src, "pnpm-lock.yaml"):
            return f"pnpm add {'-D ' if dev else ''}{name}@^{t}"
        if _has(src, "yarn.lock"):
            return f"yarn add {'-D ' if dev else ''}{name}@^{t}"
        return f"npm install {'--save-dev ' if dev else ''}{name}@^{t}"
    if eco == "PyPI":
        if _has(src, "poetry.lock"):
            return (f"poetry add {'--group dev ' if dev else ''}\"{name}>={t}\"" if finding.direct
                    else f"poetry update {name}  # transitive: if still < {t}, add \"{name}>={t}\" as a constraint")
        if _has(src, "uv.lock"):
            return f"uv add \"{name}>={t}\"" if finding.direct else f"uv lock --upgrade-package {name}"
        if _has(src, "pipfile.lock"):
            return f"pipenv install \"{name}>={t}\""
        req = next((f for f in src if os.path.basename(f).lower().endswith((".txt", ".in"))), "requirements.txt")
        return f"pin {name}>={t} in {req}, then: pip install -U \"{name}>={t}\""
    if eco == "Go":
        return f"go get {name}@{t} && go mod tidy"
    if eco == "crates.io":
        return (f"cargo update -p {name} --precise {t}" if not finding.direct
                else f"set {name} = \"{t}\" in Cargo.toml, then: cargo update -p {name}")
    if eco == "Maven":
        g, _, a = name.partition(":")
        if _has(src, "build.gradle", "build.gradle.kts"):
            return f"set implementation(\"{g}:{a}:{t}\") in build.gradle(.kts) (or a dependency constraint for transitive use)"
        return (f"set <version>{t}</version> for {g}:{a} in pom.xml "
                f"(transitive: pin it under <dependencyManagement>); verify with mvn dependency:tree -Dincludes={g}:{a}")
    if eco == "RubyGems":
        return f"bundle update {name} --conservative  # Gemfile constraint must allow >= {t}"
    if eco == "Packagist":
        return (f"composer require {name}:^{t}" if finding.direct
                else f"composer update {name} --with-dependencies")
    if eco == "NuGet":
        return f"dotnet add package {name} --version {t}"
    return f"upgrade {name} to {t}"
