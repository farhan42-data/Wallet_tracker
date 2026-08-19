"""Content-level secret scan for a generated archive.

Path rules cannot catch a credential stored under an innocent name —
config.json, settings.json, data.txt. This reads the archive's text
members and looks for material that is high-risk regardless of filename.

Two design constraints.

**It never prints what it finds.** A scanner that echoes the matched text
into CI output is itself a leak. Findings report the member path and the
rule that fired, nothing else.

**It is deliberately conservative.** A noisy scanner that rejects
legitimate code gets disabled, and a disabled scanner protects nothing.
The rules below match formats that are unambiguous — PEM private key
blocks, JWT-shaped tokens, connection strings with a non-placeholder
password — and known placeholders are allowed explicitly.

    python3 scripts/scan_archive_secrets.py ARCHIVE.zip
"""

from __future__ import annotations

import re
import sys
import zipfile

#: Values that appear in templates and documentation and are not secrets.
#: Matching one makes a finding a false positive by construction.
PLACEHOLDERS = {
    "postgres", "password", "changeme", "your-password", "secret",
    "your-secret", "example", "placeholder", "xxx", "test", "dummy",
    "your-helius-api-key", "your-supabase-anon-key", "s3nt1nel_not_a_real_secret",
    "placeholder_not_a_real_secret", "sup3rs3cret", "pw", "p",
}

#: (rule name, compiled pattern, optional group holding a value to
#: placeholder-check). Formats only — no project-specific secret is
#: embedded here, so this file is itself safe to ship.
RULES = [
    (
        "pem-private-key",
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |PGP |DSA )?PRIVATE KEY-----"),
        None,
    ),
    (
        "jwt-like-token",
        # header.payload.signature, all base64url, long enough to be real.
        re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}"),
        None,
    ),
    (
        "postgres-url-with-password",
        re.compile(r"postgres(?:ql)?(?:\+\w+)?://[^\s:/@]+:([^\s@]{3,})@"),
        1,
    ),
    (
        "aws-access-key-id",
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        None,
    ),
    (
        "openai-style-key",
        re.compile(r"\bsk-[A-Za-z0-9]{32,}\b"),
        None,
    ),
    (
        "slack-token",
        re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
        None,
    ),
    (
        "generic-assigned-secret",
        # KEY = "value" where the key names a credential and the value is
        # long and not a placeholder.
        re.compile(
            r"(?i)\b(?:api[_-]?key|secret[_-]?key|service[_-]?role[_-]?key|"
            r"access[_-]?token|auth[_-]?token|private[_-]?key)\b\s*[:=]\s*"
            r"['\"]?([A-Za-z0-9_\-]{24,})['\"]?"
        ),
        1,
    ),
]

#: Only text-ish members are read; binaries are skipped rather than
#: decoded into noise.
TEXT_SUFFIXES = (
    ".py", ".sh", ".md", ".txt", ".json", ".yml", ".yaml", ".toml", ".ini",
    ".cfg", ".env", ".example", ".ts", ".tsx", ".js", ".jsx", ".sql", ".conf",
    ".properties", ".xml", ".html", ".css", ".lock", "",
)

MAX_MEMBER_BYTES = 2 * 1024 * 1024


def _is_placeholder(value: str) -> bool:
    """True when the value is evidently not a real credential.

    Conservative on purpose. A scanner that flags every test fixture gets
    switched off, and a switched-off scanner protects nothing — so the
    exclusions here are for values that ANNOUNCE themselves as fake:
    a known placeholder word, a template slot, or a name containing a
    marker like SENTINEL / NOT_A_REAL / PLACEHOLDER.
    """
    lowered = value.strip().strip("'\"").lower()
    if lowered in PLACEHOLDERS:
        return True

    # A format slot — {password}, {s}, {self.SENTINEL}, %s, $VAR — is a
    # template, not a secret. This is what test fixtures actually contain.
    if re.match(r"^[{$%<]", lowered) or lowered.endswith("}"):
        return True

    # Values that declare themselves fake.
    for marker in ("sentinel", "not_a_real", "not-a-real", "placeholder",
                   "fake", "dummy", "example", "redacted", "xxxx"):
        if marker in lowered:
            return True

    # your-…, <…>, xxx…, change-me style templates
    return bool(re.match(r"^(your[-_]|x{3,}|change|replace)", lowered))


def scan_archive(path: str) -> list:
    findings = []
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if info.is_dir() or info.file_size > MAX_MEMBER_BYTES:
                continue
            name = info.filename
            if not name.endswith(TEXT_SUFFIXES):
                continue
            try:
                text = archive.read(name).decode("utf-8", errors="ignore")
            except Exception:
                continue

            for rule, pattern, value_group in RULES:
                for match in pattern.finditer(text):
                    if value_group is not None:
                        value = match.group(value_group)
                        if _is_placeholder(value):
                            continue
                    findings.append((name, rule))
                    break          # one finding per rule per file is enough
    return findings


def main() -> int:
    if len(sys.argv) != 2:
        sys.stderr.write("usage: scan_archive_secrets.py ARCHIVE.zip\n")
        return 2

    try:
        findings = scan_archive(sys.argv[1])
    except (OSError, zipfile.BadZipFile) as exc:
        # Fail closed: an archive that cannot be scanned is not cleared.
        sys.stderr.write(f"archive content scan could not run: {exc}\n")
        return 1

    if findings:
        sys.stderr.write("probable secrets found in archive members:\n")
        for name, rule in findings:
            # Path and rule ONLY. The matched text is never emitted.
            sys.stderr.write(f"  {name}  [{rule}]\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
