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

import io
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

#: The separator between a credential name and its value.
#:
#: Horizontal whitespace, then `:` or `=`, then horizontal whitespace,
#: then AT MOST ONE newline. Bounding it is what makes the streaming and
#: whole-string scanners equivalent.
#:
#: `\s*` on both sides permitted arbitrarily many newlines between the
#: name and the value. That is not a real assignment — no configuration
#: format puts a value twenty thousand lines from its key — but it broke
#: the invariant: with 20000 blank lines between `CLIENT_SECRET =` and
#: its value, the whole-string scanner matched and the streaming scanner
#: did not, because no line-aligned window could hold both ends.
#: Demonstrated for both the credential-assignment and project-credential
#: rules before this was bounded.
#:
#: One newline is allowed because it is genuinely used — a YAML key with
#: its value indented on the next line — and two lines sit comfortably
#: inside OVERLAP_LINES, so the guarantee holds by construction rather
#: than by luck.
#: The optional `["']` closes a quoted key, so JSON is covered:
#: `"client_secret": "…"`. That form matched neither the old grammar nor
#: the first version of this one, yet config.json is exactly the
#: innocent-filename case the content scan exists for.
ASSIGN_SEPARATOR = r"[\"']?[ \t]*[:=][ \t]*(?:\r?\n[ \t]*)?"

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
        "rpc-url-path-key",
        # A provider key carried in the URL PATH — Alchemy `/v2/<key>`,
        # Infura `/v3/<key>`. No other rule sees it: there is no
        # credential-named variable, no userinfo and no query string,
        # just a URL. This deployment's own ROBINHOOD_RPC_URL has exactly
        # this shape, so an accidental commit of it must not pass.
        #
        # Provider hosts are named rather than matching any long path
        # segment: explorer links carry 40-character addresses and
        # commit hashes in their paths, and flagging those would make
        # the scanner fire on documentation.
        re.compile(
            r"(?:alchemy\.com/v2|infura\.io/v3)/([A-Za-z0-9_\-]{16,})"
        ),
        1,
    ),
    (
        "credential-assignment",
        # A NAME that ends in a credential word, assigned a long value.
        #
        # Expressed as a suffix rule rather than a list of exact names:
        # an enumeration missed CLIENT_SECRET, JWT_SECRET,
        # DATABASE_PASSWORD and REFRESH_TOKEN, and would miss the next
        # one too. The value must still be long and non-placeholder, so
        # this does not fire on `password = "changeme"`.
        # The VALUE must be a quoted literal. Without that requirement
        # the rule matched ordinary code: `(?i)` let
        # `[A-Z0-9_]*TOKEN[A-Z0-9_]*` match `token_address`, and
        # `= parsed.token_out_address` satisfied the value pattern — 23
        # legitimate application files were flagged. A scanner that cries
        # wolf gets switched off, and a switched-off scanner protects
        # nothing.
        re.compile(
            r"(?i)\b[A-Za-z0-9_]*"
            r"(?:SECRET|PASSWORD|PASSWD|API[_-]?KEY|PRIVATE[_-]?KEY|"
            r"SERVICE[_-]?ROLE[_-]?KEY|ACCESS[_-]?TOKEN|AUTH[_-]?TOKEN|"
            r"REFRESH[_-]?TOKEN|SESSION[_-]?TOKEN|BEARER[_-]?TOKEN|"
            r"CREDENTIAL|ACCESS[_-]?KEY)"
            r"[A-Za-z0-9_]*\b" + ASSIGN_SEPARATOR +
            r"['\"]([A-Za-z0-9_\-\.+/=]{16,})['\"]"
        ),
        1,
    ),
    (
        "project-credential",
        # Names this project actually uses. Kept separate so a finding
        # says which class of secret it is.
        re.compile(
            r"(?i)\b(?:SUPABASE_SERVICE_ROLE_KEY|SUPABASE_ANON_KEY|"
            r"HELIUS_API_KEY|BIRDEYE_API_KEY|SOLANA_PRIVATE_KEY|"
            r"WALLET_PRIVATE_KEY)\b" + ASSIGN_SEPARATOR +
            r"['\"]?([A-Za-z0-9_\-\.+/=]{16,})['\"]?"
        ),
        1,
    ),
]

#: EVERY member is scanned. There is no file-type filter.
#:
#: This used to read as a filter — a tuple of extensions ending in `""`.
#: Since `name.endswith("")` is always True, the filter admitted
#: everything while the comment claimed "binaries are skipped". The
#: behaviour was right and the comment was wrong, so the comment is what
#: changed.
#:
#: Scanning everything is the correct policy here, established by
#: inspection rather than assumption:
#:
#:  - The distributable archive is source only, with no binary members.
#:    Its exact contents are enumerated by the artifact check in
#:    scripts/make-archive.sh rather than fixed here, so this note cannot
#:    drift as the repository grows.
#:  - Extensionless members carry real secrets. `backend/Dockerfile` can
#:    hold `ENV API_KEY=...`; a credential planted in `Dockerfile`,
#:    `.gitignore`, `script.py.mako` or a `.lock` file is detected today
#:    and would NOT be under an extension allowlist.
#:  - An extension allowlist is the failure mode this project keeps
#:    hitting: the `.env` suffix list, then the credential-name list,
#:    both let real material through because they enumerated instead of
#:    describing. A new file type would silently go unscanned.
#:  - Binary content does not produce false positives. Verified against
#:    256KB of random bytes, a PNG-like blob, a zero-filled file and
#:    200KB of high-entropy base64: zero findings. The rules need
#:    structured forms — a PEM header, a JWT shape, a quoted assignment
#:    after a credential-shaped name — which random data does not supply.
#:
#: Binary members are decoded with errors="ignore", so the cost of
#: over-scanning is wasted work, not a wrong answer. The cost of
#: under-scanning is a shipped credential.

#: Members above this are streamed rather than read whole. Skipping was
#: a fail-OPEN condition: a secret in a 3MB file was never looked at.
MAX_MEMBER_BYTES = 2 * 1024 * 1024

#: Streaming windows are aligned to LINE boundaries, not byte offsets.
#:
#: Byte windows with a fixed overlap were not structurally safe. Every
#: value charset in RULES excludes newline, so a credential literal
#: always lives on one line — but a byte window could still split one.
#: Demonstrated: a 20KB value placed 10KB before the 1MB boundary was
#: found by the whole-string scanner and missed by the streaming one,
#: because no window held both the opening `NAME = "` and the closing
#: quote, and the 8KB overlap began after the assignment had started.
#: Widening the overlap only moves that threshold; it cannot remove it,
#: because the value length is unbounded.
#:
#: Aligning to lines removes the failure mode instead of postponing it: a
#: match can never straddle a window, whatever the value's length. The
#: few-line overlap covers the one cross-line construct the rules allow —
#: `\s*` around the `[:=]` separator, so `NAME =` and its value may sit
#: on adjacent lines.
WINDOW_TARGET_BYTES = 1024 * 1024
OVERLAP_LINES = 4

#: One logical line this large is a blob, not source. Rather than
#: truncate it silently — a fail-open miss — the member is reported as
#: unscannable. Bounded, explicit and tested.
MAX_LINE_BYTES = 4 * 1024 * 1024


class OversizedLine(RuntimeError):
    """A single line too large to scan without unbounded buffering."""


def _is_placeholder(value: str) -> bool:
    """True when the value is a placeholder BY FORM, not by vocabulary.

    The distinction matters. An earlier version dismissed any value
    containing `fake`, `dummy`, `example`, `redacted`, `placeholder` or
    `xxxx` anywhere inside it, so `prefix_fake_XYZZY123456789012345` was
    accepted — a real credential could hide by containing a suspicious
    word. It also treated any all-lowercase value as a source identifier,
    which accepted 30-character random lowercase and 32-character hex
    credentials.

    A placeholder must now ANNOUNCE itself structurally:

      - it is one of a short list of exact known values;
      - it is a template slot: {...}, ${...}, <...>, %s;
      - it begins with a recognised template prefix: your-, change,
        replace, xxx;
      - it is a dotted attribute path, which is code rather than data.

    Everything else is treated as credential material. The scanner must
    not become quiet by becoming blind.
    """
    raw = value.strip().strip("'\"")
    lowered = raw.lower()

    # 1 — exact known values. Matched whole, never as substrings.
    if lowered in PLACEHOLDERS:
        return True

    # 2 — template slots. `{token}`, `${TOKEN}`, `<YOUR_TOKEN>`, `%s`,
    #     and f-string fragments such as `{self.SENTINEL}`.
    if re.match(r"^[{<]", raw) or raw.startswith("${") or raw.startswith("%"):
        return True
    if raw.endswith("}") and "{" in raw:
        return True
    if raw.endswith(">") and raw.startswith("<"):
        return True

    # 3 — template prefixes, anchored at the START so a credential
    #     cannot qualify by containing one somewhere in the middle.
    if re.match(r"^(your[-_]|change[-_]?me|replace[-_]|x{3,}$|x{3,}[-_])", lowered):
        return True

    # 4 — a dotted attribute path is source code, not a credential:
    #     `settings.helius_api_key`, `parsed.token_out_address`.
    #
    #     A DOT is required. Accepting any all-lowercase token as an
    #     "identifier" is what let random lowercase and hex credentials
    #     through, since those are indistinguishable from a long
    #     identifier by shape alone.
    if re.match(r"^[a-z_][a-z0-9_]*(\.[a-z_][a-z0-9_]*)+$", raw):
        return True

    return False


def scan_archive(path: str) -> list:
    findings = []
    with zipfile.ZipFile(path) as archive:
        for info in archive.infolist():
            if info.is_dir():
                continue
            name = info.filename

            seen = set()
            try:
                if info.file_size <= MAX_MEMBER_BYTES:
                    chunks = iter([archive.read(name).decode("utf-8", errors="ignore")])
                else:
                    # Consumed lazily; materialising it would hold the
                    # whole member in memory and defeat the streaming.
                    chunks = _stream_chunks(archive, name)

                # Iterated INSIDE the try, because the generator reads
                # lazily — a failure surfaces here, not at creation.
                for text in chunks:
                    for rule, pattern, value_group in RULES:
                        if rule in seen:
                            continue
                        for match in pattern.finditer(text):
                            if value_group is not None:
                                if _is_placeholder(match.group(value_group)):
                                    continue
                            findings.append((name, rule))
                            seen.add(rule)
                            break
            except OversizedLine:
                findings.append((name, "unscannable-oversized-line"))
            except Exception as exc:
                # Fail closed: a member that cannot be read is not cleared.
                findings.append((name, f"unreadable-member:{type(exc).__name__}"))
    return findings


def _stream_chunks(archive, name):
    """Yield overlapping windows of a large member, aligned to lines.

    A credential literal cannot contain a newline — no value charset in
    RULES admits one — so a line is the natural atom. Windows therefore
    never split a match, however long the value is, and memory stays
    bounded by the window rather than by the member.
    """
    window = []
    size = 0
    with archive.open(name) as handle:
        stream = io.TextIOWrapper(
            handle, encoding="utf-8", errors="ignore", newline=""
        )
        for line in stream:
            if len(line) > MAX_LINE_BYTES:
                raise OversizedLine(
                    f"{name}: a single line exceeds {MAX_LINE_BYTES} bytes"
                )
            window.append(line)
            size += len(line)
            if size >= WINDOW_TARGET_BYTES:
                yield "".join(window)
                # Carry a few lines so the one cross-line construct the
                # rules allow — `NAME =` and its value on adjacent lines —
                # is still seen whole.
                window = window[-OVERLAP_LINES:]
                size = sum(len(part) for part in window)
    if window:
        yield "".join(window)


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
