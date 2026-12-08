"""Human-readable names for the CWE ids advisories cite most often.

The graph shows a CWE node per weakness class; a bare "CWE-79" means nothing
to most readers. This covers the MITRE CWE Top 25 plus the other classes that
show up regularly in OSV/GHSA advisories. Unknown ids keep just the id and the
link to their MITRE page.
"""

from __future__ import annotations

import re
from typing import Optional

CWE_NAMES = {
    "CWE-20": "Improper Input Validation",
    "CWE-22": "Path Traversal",
    "CWE-74": "Injection",
    "CWE-77": "Command Injection",
    "CWE-78": "OS Command Injection",
    "CWE-79": "Cross-site Scripting (XSS)",
    "CWE-89": "SQL Injection",
    "CWE-94": "Code Injection",
    "CWE-116": "Improper Encoding or Escaping of Output",
    "CWE-119": "Buffer Overflow (memory bounds)",
    "CWE-125": "Out-of-bounds Read",
    "CWE-190": "Integer Overflow",
    "CWE-200": "Exposure of Sensitive Information",
    "CWE-208": "Observable Timing Discrepancy",
    "CWE-252": "Unchecked Return Value",
    "CWE-269": "Improper Privilege Management",
    "CWE-276": "Incorrect Default Permissions",
    "CWE-287": "Improper Authentication",
    "CWE-295": "Improper Certificate Validation",
    "CWE-306": "Missing Authentication for Critical Function",
    "CWE-311": "Missing Encryption of Sensitive Data",
    "CWE-327": "Broken or Risky Cryptographic Algorithm",
    "CWE-330": "Insufficiently Random Values",
    "CWE-345": "Insufficient Verification of Data Authenticity",
    "CWE-347": "Improper Verification of Cryptographic Signature",
    "CWE-352": "Cross-Site Request Forgery (CSRF)",
    "CWE-362": "Race Condition",
    "CWE-384": "Session Fixation",
    "CWE-400": "Uncontrolled Resource Consumption (DoS)",
    "CWE-401": "Memory Leak",
    "CWE-407": "Inefficient Algorithmic Complexity",
    "CWE-416": "Use After Free",
    "CWE-434": "Unrestricted File Upload",
    "CWE-436": "Interpretation Conflict",
    "CWE-444": "HTTP Request Smuggling",
    "CWE-476": "NULL Pointer Dereference",
    "CWE-502": "Deserialization of Untrusted Data",
    "CWE-522": "Insufficiently Protected Credentials",
    "CWE-601": "Open Redirect",
    "CWE-611": "XML External Entity (XXE)",
    "CWE-613": "Insufficient Session Expiration",
    "CWE-639": "Authorization Bypass Through User-Controlled Key (IDOR)",
    "CWE-668": "Exposure of Resource to Wrong Sphere",
    "CWE-674": "Uncontrolled Recursion",
    "CWE-693": "Protection Mechanism Failure",
    "CWE-697": "Incorrect Comparison",
    "CWE-703": "Improper Handling of Exceptional Conditions",
    "CWE-732": "Incorrect Permission Assignment",
    "CWE-770": "Allocation of Resources Without Limits",
    "CWE-787": "Out-of-bounds Write",
    "CWE-798": "Hard-coded Credentials",
    "CWE-835": "Infinite Loop",
    "CWE-862": "Missing Authorization",
    "CWE-863": "Incorrect Authorization",
    "CWE-915": "Mass Assignment (prototype pollution)",
    "CWE-918": "Server-Side Request Forgery (SSRF)",
    "CWE-1021": "Clickjacking",
    "CWE-1321": "Prototype Pollution",
    "CWE-1333": "Regular Expression DoS (ReDoS)",
}


def cwe_name(cwe_id: str) -> Optional[str]:
    return CWE_NAMES.get((cwe_id or "").strip().upper())


def cwe_url(cwe_id: str) -> Optional[str]:
    match = re.match(r"^CWE-(\d+)$", (cwe_id or "").strip().upper())
    return f"https://cwe.mitre.org/data/definitions/{match.group(1)}.html" if match else None
