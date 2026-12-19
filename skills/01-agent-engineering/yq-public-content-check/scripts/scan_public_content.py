#!/usr/bin/env python3
"""Deterministic fail-closed privacy & secret scanner for public-facing content.

Reads personal identifiers exclusively from a local private denylist file
(YQ_PRIVACY_DENYLIST env var or ~/.yq-privacy/denylist.txt). Contains zero
hardcoded personal identifiers. Never echoes matched denylist literals.

Exit codes:
  0  Clean (no hits)
  1  Hits found (confirmation required before any public action)
  2  Fail-closed error (missing/unreadable/invalid denylist or runtime error)
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import struct
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import zipfile
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable

DEFAULT_DENYLIST_PATH = Path.home() / ".yq-privacy" / "denylist.txt"
ENV_DENYLIST = "YQ_PRIVACY_DENYLIST"

ARCHIVE_EXTS = {".zip", ".docx", ".xlsx", ".pptx", ".epub", ".whl"}
TAR_EXTS = {".tgz", ".tar"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
VIDEO_AUDIO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".avi", ".mp3", ".wav", ".m4a", ".ogg", ".flac"}
PDF_EXTS = {".pdf"}
TEXT_IMAGE_EXTS = {".svg"}
SKIP_DIR_NAMES = {".git"}

MAX_BLOB_BYTES_TEXT = 12 * 1024 * 1024
MAX_BLOB_BYTES_BINARY = 25 * 1024 * 1024
MAX_ZIP_TOTAL_BYTES = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 2000
MAX_MATCHES_PER_RULE = 5
MAX_SAMPLE_LEN = 110


@dataclass(frozen=True)
class Finding:
    tier: str          # P0, P1, P2, SECRET, MANUAL
    category: str      # denylist, generic, secret, visual, metadata
    rule: str
    source: str
    line: int
    masked_sample: str


@dataclass(frozen=True)
class DenylistEntry:
    tier: str          # P0, P1, P2
    raw_len: int
    patterns: tuple[re.Pattern[str], ...]
    needles_low: tuple[str, ...]
    utf16_needles: tuple[bytes, ...]


@dataclass(frozen=True)
class Denylist:
    path: Path
    entries: tuple[DenylistEntry, ...]
    allow_terms_low: tuple[str, ...]
    allow_patterns: tuple[re.Pattern[str], ...]
    allow_utf16_low: tuple[bytes, ...]


@dataclass(frozen=True)
class GenericRule:
    name: str
    tier: str
    category: str
    pattern: re.Pattern[str]
    needles_low: tuple[str, ...] | None
    mask_mode: str = "snippet"  # "digits", "secret", "email", "path", "url", "snippet"


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text)


def _unicode_escape_regex(term: str) -> str:
    parts = []
    for ch in term:
        code = ord(ch)
        if code > 127:
            parts.append(rf"\\u{code:04x}")
        else:
            parts.append(re.escape(ch))
    return r"(?:\\u0020|\s|[\-_])?".join(parts) if _has_cjk(term) else "".join(parts)


def _url_encoded_variants(term: str) -> tuple[re.Pattern[str], tuple[str, ...]]:
    enc_full = urllib.parse.quote(term, encoding="utf-8").lower()
    if not _has_cjk(term):
        return re.compile(re.escape(enc_full), re.I), (enc_full,)
    sep = r"(?:%20|\s|\+|%c2%b7|%2d|%5f)?"
    char_encs = [urllib.parse.quote(ch, encoding="utf-8").lower() for ch in term]
    pat = re.compile(sep.join(re.escape(c) for c in char_encs), re.I)
    return pat, (char_encs[0],)


def _build_entry(tier: str, term: str) -> DenylistEntry:
    term_low = term.lower()
    patterns: list[re.Pattern[str]] = []
    needles: set[str] = set()
    utf16_needles: set[bytes] = set()

    if _has_cjk(term):
        # 1. Exact UTF-8
        patterns.append(re.compile(re.escape(term)))
        needles.add(term_low)
        # 2. Spaced / separator variant between CJK chars
        if len(term) >= 2:
            spaced_pat = r"[\s_\-\.·\u00a0]{0,3}".join(re.escape(ch) for ch in term)
            patterns.append(re.compile(spaced_pat))
            needles.add(term[0].lower())
        # 3. \uXXXX escape (case-insensitive for hex digits)
        u_pat = _unicode_escape_regex(term)
        patterns.append(re.compile(u_pat, re.I))
        needles.add(rf"\u{ord(term[0]):04x}".lower())
        # 4. URL-encoded UTF-8
        url_pat, url_needles = _url_encoded_variants(term)
        patterns.append(url_pat)
        needles.update(url_needles)
        # 5. UTF-16LE bytes
        utf16_needles.add(term.encode("utf-16le"))
    else:
        # Short pure alphanumeric tokens use word boundaries to cut noise
        if len(term) <= 4 and re.fullmatch(r"[A-Za-z0-9]+", term):
            patterns.append(re.compile(rf"\b{re.escape(term)}\b", re.I))
        else:
            patterns.append(re.compile(re.escape(term), re.I))
        needles.add(term_low)
        utf16_needles.add(term.encode("utf-16le"))
        utf16_needles.add(term_low.encode("utf-16le"))

    return DenylistEntry(
        tier=tier,
        raw_len=len(term),
        patterns=tuple(patterns),
        needles_low=tuple(needles),
        utf16_needles=tuple(utf16_needles),
    )


def resolve_denylist_path(override: str | None) -> Path:
    if override:
        return Path(override).expanduser()
    env_val = os.environ.get(ENV_DENYLIST)
    if env_val:
        return Path(env_val).expanduser()
    return DEFAULT_DENYLIST_PATH


def load_denylist(path: Path) -> Denylist:
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(
            f"Privacy denylist not found: {path}. "
            f"Fail-closed: refusing to pass scan without a valid denylist."
        )
    try:
        content = path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise RuntimeError(f"Cannot read privacy denylist {path}: {exc}") from exc

    entries: list[DenylistEntry] = []
    allow_terms: list[str] = []

    for lineno, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"Invalid denylist line {lineno} (expected PREFIX:term): missing ':'")
        prefix, _, term = line.partition(":")
        prefix = prefix.strip().upper()
        term = term.strip()
        if not term:
            raise ValueError(f"Invalid denylist line {lineno}: empty term for {prefix}")
        if prefix in {"P0", "P1", "P2"}:
            entries.append(_build_entry(prefix, term))
        elif prefix == "ALLOW":
            allow_terms.append(term)
        else:
            raise ValueError(f"Invalid denylist line {lineno}: unknown prefix '{prefix}'")

    if not entries:
        raise ValueError(
            f"Privacy denylist {path} contains zero P0/P1/P2 entries. "
            f"Fail-closed: refusing to pass scan with an empty denylist."
        )

    allow_terms_low = tuple(t.lower() for t in allow_terms)
    allow_patterns = tuple(re.compile(re.escape(t), re.I) for t in allow_terms)
    allow_utf16_low = tuple(t.lower().encode("utf-16le") for t in allow_terms)

    return Denylist(
        path=path,
        entries=tuple(entries),
        allow_terms_low=allow_terms_low,
        allow_patterns=allow_patterns,
        allow_utf16_low=allow_utf16_low,
    )


GENERIC_RULES: tuple[GenericRule, ...] = (
    # Indirect triangulation & personal docs
    GenericRule(
        "invoice_20digit", "P2", "generic",
        re.compile(r"(?<!\d)(?:2[456]\d{18})(?!\d)"),
        None, "digits",
    ),
    GenericRule(
        "eticket_25digit", "P2", "generic",
        re.compile(r"(?<!\d)10\d{23}(?!\d)"),
        None, "digits",
    ),
    GenericRule(
        "uscc_18char", "P2", "generic",
        re.compile(r"(?<![0-9A-Za-z])(?:9[123]\d{6}[0-9A-HJ-NPQRTUWXY]{10})(?![0-9A-Za-z])"),
        None, "digits",
    ),
    GenericRule(
        "cn_id_18digit", "P0", "generic",
        re.compile(r"(?<!\d)(?:[1-6]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?!\d)"),
        None, "digits",
    ),
    GenericRule(
        "cn_phone_11digit", "P2", "generic",
        re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
        None, "digits",
    ),
    GenericRule(
        "guest_folio_gnum", "P2", "generic",
        re.compile(r"G#:\s*\d{6,12}", re.I),
        ("g#:",), "digits",
    ),
    GenericRule(
        "signed_url", "P2", "generic",
        re.compile(
            r"https?://[^\s\"'<>)]{4,}(?:Signature=|X-Amz-Signature=|OSSAccessKeyId=|AccessKeyId=)[^\s\"'<>)]{4,}"
            r"|https?://[^\s\"'<>)]{4,}Expires=\d+[^\s\"'<>)]{0,200}(?:token|sig|signature)=[^\s\"'<>)]{4,}",
            re.I,
        ),
        ("signature=", "accesskeyid=", "expires="), "url",
    ),
    GenericRule(
        "invoice_platform_url", "P2", "generic",
        re.compile(
            r"https?://(?:files\.pdd-fapiao\.com|nnfp\.jss\.com\.cn|fpyun|kpbyd|fp\.baiwang|einvoice\.jd\.com|[^\s/]*51fapiao\.cn)[^\s\"'<>)]{4,}",
            re.I,
        ),
        ("pdd-fapiao", "nnfp.jss.com.cn", "fpyun", "kpbyd", "fp.baiwang", "einvoice.jd.com", "51fapiao.cn"), "url",
    ),
    GenericRule(
        "local_user_path", "P1", "generic",
        re.compile(r"(?:[A-Za-z]:\\{1,2}Users\\{1,2}|/Users/|/home/)([A-Za-z0-9._\-]{2,40})"),
        ("users\\", "users/", "/home/"), "path",
    ),
    GenericRule(
        "email_non_noreply", "P2", "generic",
        re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{2,64}@[A-Za-z0-9.\-]{2,128}\.[A-Za-z]{2,12}(?![A-Za-z0-9])"),
        ("@",), "email",
    ),
    GenericRule(
        "manual_review_doc_keyword", "MANUAL", "metadata",
        re.compile(
            "|".join((
                "\u6c34\u5355", "\u7ed3\u8d26\u5355", "\u5ba2\u4eba\u59d3\u540d",
                "\u5165\u4f4f\u65e5\u671f", "\u79bb\u5e97\u65e5\u671f", "\u884c\u7a0b\u5355",
                "\u5f00\u7968\u4eba", "\u65c5\u5ba2\u59d3\u540d", "Guest " + "Folio", "Invoiced " + "To",
            )),
            re.I,
        ),
        (
            "\u6c34\u5355", "\u7ed3\u8d26\u5355", "\u5ba2\u4eba\u59d3\u540d",
            "\u5165\u4f4f\u65e5\u671f", "\u79bb\u5e97\u65e5\u671f", "\u884c\u7a0b\u5355",
            "\u5f00\u7968\u4eba", "\u65c5\u5ba2\u59d3\u540d", "guest " + "folio", "invoiced " + "to",
        ),
        "snippet",
    ),
    # Secrets & credentials
    GenericRule(
        "secret_openai_sk", "SECRET", "secret",
        re.compile(r"\bsk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_\-]{20,}\b"),
        ("sk-",), "secret",
    ),
    GenericRule(
        "secret_github_pat", "SECRET", "secret",
        re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b"),
        ("ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"), "secret",
    ),
    GenericRule(
        "secret_aws_akia", "SECRET", "secret",
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        ("akia",), "secret",
    ),
    GenericRule(
        "secret_google_aiza", "SECRET", "secret",
        re.compile(r"\bAIza[0-9A-Za-z\-_]{35}\b"),
        ("aiza",), "secret",
    ),
    GenericRule(
        "secret_slack_xox", "SECRET", "secret",
        re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{20,}\b"),
        ("xox",), "secret",
    ),
    GenericRule(
        "secret_private_key", "SECRET", "secret",
        re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY-----"),
        ("private key-----",), "secret",
    ),
    GenericRule(
        "secret_npm_token", "SECRET", "secret",
        re.compile(r"\bnpm_[A-Za-z0-9]{36}\b"),
        ("npm_",), "secret",
    ),
    GenericRule(
        "secret_resend_re", "SECRET", "secret",
        re.compile(r"\bre_[A-Za-z0-9_]{24,}\b"),
        ("re_",), "secret",
    ),
    GenericRule(
        "secret_gitlab_pat", "SECRET", "secret",
        re.compile(r"\bglpat-[A-Za-z0-9\-_]{20,}\b"),
        ("glpat-",), "secret",
    ),
    GenericRule(
        "secret_conn_string", "SECRET", "secret",
        re.compile(r"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis)://[^:\s'\"]+:[^@\s'\"]{4,}@[^\s'\"]+", re.I),
        ("://",), "secret",
    ),
    GenericRule(
        "secret_assign", "SECRET", "secret",
        re.compile(r"(?:imap_pass|smtp_pass|mail_pass|email_pass|api_key|api_secret|access_token|secret_key)\s*[:=]\s*['\"]([^'\"]{8,})['\"]", re.I),
        ("imap_pass", "smtp_pass", "mail_pass", "email_pass", "api_key", "api_secret", "access_token", "secret_key"), "secret",
    ),
)

IGNORED_EMAIL_DOMAINS = {
    "users.noreply.github.com", "noreply.github.com",
    "example.com", "example.org", "example.net", "example.invalid",
    "test.com", "test.local", "localhost", "domain.com", "company.com",
    "w3.org", "schemas.openxmlformats.org", "schemas.microsoft.com",
    "purl.org", "json-schema.org", "npmjs.org", "python.org",
    "github.com", "anthropic.com", "openai.com", "apple.com", "microsoft.com", "google.com", "mozilla.org",
}
IGNORED_EMAIL_EXACT = {
    "a@qq.com", "b@qq.com", "test@qq.com", "user@qq.com", "foo@bar.com",
    "name@email.com", "your@email.com", "you@example.com", "user@example.com",
}
IGNORED_LOCAL_USERS = {
    "example", "user", "username", "yourname", "your-name", "your_user",
    "admin", "root", "ubuntu", "runner", "actions", "ci", "dev", "test",
    "alice", "bob", "default", "public", "guest", "postgres", "node", "app",
    "xxx", "name", "home",
}
IMAGE_RETINA_RE = re.compile(r"^\d+x\d+@\dx\.(?:png|jpg|jpeg|webp)$", re.I)
SYNTHETIC_INVOICE_RE = re.compile(r"^(?:\d{4}0{12,}\d{0,4}|(\d)\1{19}|1234567890\d{10})$")
SYNTHETIC_USCC_RE = re.compile(r"^91110{10,}[0-9A-Z]*$")
SYNTHETIC_PHONES = {
    "13800138000", "13900000000", "13800000000", "18888888888",
    "13000000000", "13100000000", "13600000000", "13912345678", "13812345678",
}
PLACEHOLDER_SECRET_WORDS = (
    "redacted", "example", "placeholder", "your-api-key", "your_api_key",
    "test-key", "dummy", "changeme", "replace_me", "xxxx", "fake", "mock",
    "sample", "invalid", "empty", "none", "null", "roundtrip", "00000000",
    "11111111", "12345678", "abcdefgh",
)


def _compute_allow_spans(text: str, denylist: Denylist) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for pat in denylist.allow_patterns:
        for m in pat.finditer(text):
            spans.append((m.start(), m.end()))
    return spans


def _is_covered(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    for a_start, a_end in spans:
        if a_start <= start and end <= a_end:
            return True
    return False


def _scrub_denylist_from_snippet(snip: str, denylist: Denylist) -> str:
    """Guarantee no denylist term leaks inside a generic rule snippet."""
    allow_spans = _compute_allow_spans(snip, denylist)
    out = snip
    for entry in denylist.entries:
        for pat in entry.patterns:
            def _repl(m: re.Match[str], t: str = entry.tier) -> str:
                if _is_covered(m.start(), m.end(), allow_spans):
                    return m.group(0)
                return f"[DENYLIST:{t}]"
            out = pat.sub(_repl, out)
            allow_spans = _compute_allow_spans(out, denylist)
    return out


def _mask_digits(s: str) -> str:
    if len(s) <= 8:
        return s[:2] + "*" * max(0, len(s) - 4) + s[-2:]
    return s[:4] + "****" + s[-4:]


def _mask_secret(s: str) -> str:
    if len(s) <= 10:
        return "***REDACTED***"
    return s[:6] + "****" + s[-2:]


def _mask_email(s: str) -> str:
    local, _, domain = s.partition("@")
    ml = (local[0] + "*") if len(local) <= 2 else (local[:2] + "***" + local[-1])
    return f"{ml}@{domain}"


def _mask_url(s: str) -> str:
    parsed = urllib.parse.urlsplit(s)
    host = parsed.netloc
    return f"{parsed.scheme}://{host}/[REDACTED_URL_PATH_QUERY]"


def _format_sample(rule: GenericRule, text: str, m: re.Match[str], denylist: Denylist) -> str:
    val = m.group(0)
    if rule.mask_mode == "digits":
        return _mask_digits(val)
    if rule.mask_mode == "secret":
        return _mask_secret(val)
    if rule.mask_mode == "email":
        return _mask_email(val)
    if rule.mask_mode == "url":
        return _mask_url(val)
    if rule.mask_mode == "path":
        user = m.group(1) if m.lastindex else ""
        masked = (user[:1] + "***" + user[-1:]) if len(user) > 2 else "***"
        prefix = val[: val.rfind(user)] if user and user in val else val[:8]
        return _scrub_denylist_from_snippet(prefix + masked, denylist)
    start = max(0, m.start() - 20)
    end = min(len(text), m.end() + 20)
    snip = text[start:end].replace("\n", " ").replace("\r", " ")
    return _scrub_denylist_from_snippet(snip, denylist)[:MAX_SAMPLE_LEN]


def _is_generic_fp(
    rule: GenericRule,
    m: re.Match[str],
    line: str,
    rel_s: int,
    rel_e: int,
    allow_spans: list[tuple[int, int]],
    abs_s: int,
    abs_e: int,
) -> bool:
    val = m.group(0)
    if rule.name == "invoice_20digit":
        return bool(SYNTHETIC_INVOICE_RE.match(val))
    if rule.name == "uscc_18char":
        return bool(SYNTHETIC_USCC_RE.match(val))
    if rule.name == "cn_phone_11digit":
        if val in SYNTHETIC_PHONES or re.match(r"^1[3-9]0{7,}", val):
            return True
        ctx = line[max(0, rel_s - 20):min(len(line), rel_e + 20)]
        if re.search(r"[0-9a-f]{12,}" + re.escape(val) + r"|" + re.escape(val) + r"[0-9a-f]{6,}", ctx, re.I):
            return True
        if re.match(r"^1[678]\d{9}$", val) and any(k in ctx.lower() for k in ("timestamp", "epoch", "created_at", "updated_at")):
            return True
    if rule.name == "local_user_path":
        user = (m.group(1) or "").lower().rstrip("\\/")
        if user in IGNORED_LOCAL_USERS or user.startswith(("<", "%", "$", "{")):
            return True
        if _is_covered(abs_s, abs_e, allow_spans):
            return True
    if rule.name == "email_non_noreply":
        low = val.lower()
        if _is_covered(abs_s, abs_e, allow_spans):
            return True
        if low in IGNORED_EMAIL_EXACT or IMAGE_RETINA_RE.match(low):
            return True
        _, _, domain = low.partition("@")
        if domain in IGNORED_EMAIL_DOMAINS or domain.endswith(
            (".invalid", ".local", ".test", ".png", ".jpg", ".svg", ".webp", ".ts", ".js")
        ):
            return True
    if rule.name == "secret_assign":
        assigned = (m.group(1) or "").lower()
        if any(w in assigned for w in PLACEHOLDER_SECRET_WORDS) or assigned.startswith(
            ("<", "$", "{", "%", "env", "os.", "process.")
        ):
            return True
        if re.fullmatch(r"[a-z_\-\.]+", assigned) and len(assigned) < 20:
            return True
    if rule.name in {
        "secret_openai_sk", "secret_github_pat", "secret_aws_akia",
        "secret_google_aiza", "secret_slack_xox", "secret_npm_token",
    }:
        low = val.lower()
        if any(w in low for w in PLACEHOLDER_SECRET_WORDS):
            return True
    return False


def scan_text(text: str, source: str, denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    if not text:
        return findings
    low = text.lower()
    allow_spans = _compute_allow_spans(text, denylist)

    # 1. Private denylist entries (never emit matched literal)
    for idx, entry in enumerate(denylist.entries):
        if not any(n in low for n in entry.needles_low):
            continue
        hits_for_entry = 0
        for pat in entry.patterns:
            for m in pat.finditer(text):
                if _is_covered(m.start(), m.end(), allow_spans):
                    continue
                lineno = text.count("\n", 0, m.start()) + 1
                findings.append(Finding(
                    tier=entry.tier,
                    category="denylist",
                    rule=f"denylist_entry_{idx + 1}",
                    source=source,
                    line=lineno,
                    masked_sample=f"[DENYLIST:{entry.tier}]",
                ))
                hits_for_entry += 1
                if hits_for_entry >= MAX_MATCHES_PER_RULE:
                    break
            if hits_for_entry >= MAX_MATCHES_PER_RULE:
                break

    # 2. Generic rules
    for rule in GENERIC_RULES:
        if rule.needles_low is not None and not any(n in low for n in rule.needles_low):
            continue
        count = 0
        for m in rule.pattern.finditer(text):
            s_idx, e_idx = m.start(), m.end()
            l_start = text.rfind("\n", 0, s_idx) + 1
            l_end = text.find("\n", e_idx)
            if l_end == -1:
                l_end = len(text)
            line = text[l_start:l_end]
            if _is_generic_fp(rule, m, line, s_idx - l_start, e_idx - l_start, allow_spans, s_idx, e_idx):
                continue
            lineno = text.count("\n", 0, s_idx) + 1
            findings.append(Finding(
                tier=rule.tier,
                category=rule.category,
                rule=rule.name,
                source=source,
                line=lineno,
                masked_sample=_format_sample(rule, text, m, denylist),
            ))
            count += 1
            if count >= MAX_MATCHES_PER_RULE:
                break

    return findings


def scan_bytes_utf16(data: bytes, source: str, denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    if not data:
        return findings
    allow_positions: list[tuple[int, int]] = []
    for a_needle in denylist.allow_utf16_low:
        if not a_needle:
            continue
        pos = 0
        while True:
            idx = data.lower().find(a_needle, pos)
            if idx == -1:
                break
            allow_positions.append((idx, idx + len(a_needle)))
            pos = idx + 2

    for idx, entry in enumerate(denylist.entries):
        matched = False
        for needle in entry.utf16_needles:
            pos = data.find(needle)
            while pos != -1:
                end = pos + len(needle)
                if not _is_covered(pos, end, allow_positions):
                    matched = True
                    break
                pos = data.find(needle, pos + 2)
            if matched:
                break
        if matched:
            findings.append(Finding(
                tier=entry.tier,
                category="denylist",
                rule=f"denylist_utf16_{idx + 1}",
                source=source,
                line=0,
                masked_sample=f"[DENYLIST:{entry.tier}] (UTF-16LE)",
            ))
    return findings


def extract_png_metadata(data: bytes) -> str:
    parts: list[str] = []
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ""
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        cdata = data[pos + 8:pos + 8 + length]
        pos += 12 + length
        if ctype == b"tEXt":
            parts.append(cdata.decode("latin1", errors="ignore").replace("\x00", ": "))
        elif ctype == b"iTXt":
            parts.append(cdata.decode("utf-8", errors="ignore").replace("\x00", " "))
        elif ctype == b"zTXt":
            sep = cdata.find(b"\x00")
            if sep != -1 and sep + 2 <= len(cdata):
                key = cdata[:sep].decode("latin1", errors="ignore")
                try:
                    val = zlib.decompress(cdata[sep + 2:]).decode("utf-8", errors="ignore")
                    parts.append(f"{key}: {val}")
                except Exception:
                    pass
        if ctype == b"IEND":
            break
    return "\n".join(parts)


def extract_jpeg_metadata(data: bytes) -> str:
    parts: list[str] = []
    try:
        from PIL import Image, ExifTags  # type: ignore
        img = Image.open(io.BytesIO(data))
        for k, v in (img.info or {}).items():
            if k in ("exif", "xmp", "comment", "icc_profile"):
                txt = v.decode("utf-8", errors="ignore") if isinstance(v, bytes) else str(v)
                parts.append(f"{k}: {txt[:4000]}")
        exif = img.getexif()
        if exif:
            for tag_id, val in exif.items():
                parts.append(f"EXIF.{ExifTags.TAGS.get(tag_id, str(tag_id))}: {val}")
    except Exception:
        pass
    xmp_idx = data.find(b"<x:xmpmeta")
    if xmp_idx != -1:
        end = data.find(b"</x:xmpmeta>", xmp_idx)
        if end != -1:
            parts.append(data[xmp_idx:end + 12].decode("utf-8", errors="ignore"))
    return "\n".join(parts)


def extract_pdf_text_and_meta(data: bytes) -> tuple[str, bool]:
    try:
        from pypdf import PdfReader  # type: ignore
        reader = PdfReader(io.BytesIO(data))
        parts = []
        if reader.metadata:
            parts.append(str(dict(reader.metadata)))
        for page in reader.pages:
            parts.append(page.extract_text() or "")
        return "\n".join(parts), True
    except Exception:
        pass
    try:
        import pymupdf  # type: ignore
        doc = pymupdf.open(stream=data, filetype="pdf")
        parts = [json.dumps(doc.metadata, ensure_ascii=False)] if doc.metadata else []
        for page in doc:
            parts.append(page.get_text("text"))
        doc.close()
        return "\n".join(parts), True
    except Exception:
        return data.decode("latin1", errors="ignore")[:100000], False


def _decode_text_best_effort(data: bytes) -> str:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("utf-8", errors="ignore")


def scan_bytes(data: bytes, source: str, denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    ext = Path(source).suffix.lower()

    if ext in VIDEO_AUDIO_EXTS:
        findings.append(Finding(
            tier="MANUAL", category="visual", rule="manual_visual_review",
            source=source, line=0,
            masked_sample="音视频文件：需人工目视/听觉检查隐私信息后再公开",
        ))
        return findings

    if ext in IMAGE_EXTS:
        if len(data) <= MAX_BLOB_BYTES_BINARY:
            meta = extract_png_metadata(data) if ext == ".png" else extract_jpeg_metadata(data)
            if meta:
                findings.extend(scan_text(meta, f"{source}#metadata", denylist))
            findings.extend(scan_bytes_utf16(data, source, denylist))
        findings.append(Finding(
            tier="MANUAL", category="visual", rule="manual_visual_review",
            source=source, line=0,
            masked_sample="图片文件：需人工目视检查画面中的姓名/路径/头像/单据后再公开",
        ))
        return findings

    if ext in TEXT_IMAGE_EXTS:
        txt = _decode_text_best_effort(data[:MAX_BLOB_BYTES_TEXT])
        findings.extend(scan_text(txt, source, denylist))
        findings.append(Finding(
            tier="MANUAL", category="visual", rule="manual_visual_review",
            source=source, line=0,
            masked_sample="SVG 矢量图：已扫描文本，仍需人工目视检查画面内容",
        ))
        return findings

    if ext in PDF_EXTS:
        if len(data) <= MAX_BLOB_BYTES_BINARY:
            txt, parsed_ok = extract_pdf_text_and_meta(data)
            findings.extend(scan_text(txt, f"{source}#pdf", denylist))
            findings.extend(scan_bytes_utf16(data, source, denylist))
            if not parsed_ok:
                findings.append(Finding(
                    tier="MANUAL", category="metadata", rule="pdf_manual_review",
                    source=source, line=0,
                    masked_sample="PDF 解析库不可用，已做原始字节检查；需人工复核内容",
                ))
        return findings

    if ext in ARCHIVE_EXTS:
        if len(data) <= MAX_BLOB_BYTES_BINARY:
            try:
                total = 0
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    for info in zf.infolist()[:MAX_ZIP_ENTRIES]:
                        if info.is_dir():
                            continue
                        if info.file_size > MAX_BLOB_BYTES_TEXT:
                            continue
                        total += info.file_size
                        if total > MAX_ZIP_TOTAL_BYTES:
                            break
                        inner_bytes = zf.read(info)
                        inner_src = f"{source}!{info.filename}"
                        inner_ext = Path(info.filename).suffix.lower()
                        if inner_ext in IMAGE_EXTS or inner_ext in VIDEO_AUDIO_EXTS or inner_ext in PDF_EXTS:
                            findings.extend(scan_bytes(inner_bytes, inner_src, denylist))
                        else:
                            findings.extend(scan_text(_decode_text_best_effort(inner_bytes), inner_src, denylist))
                            findings.extend(scan_bytes_utf16(inner_bytes, inner_src, denylist))
            except Exception:
                findings.append(Finding(
                    tier="MANUAL", category="metadata", rule="archive_unreadable",
                    source=source, line=0,
                    masked_sample="压缩包/Office 文档无法解压，需人工核查",
                ))
        return findings

    if ext in TAR_EXTS:
        if len(data) <= MAX_BLOB_BYTES_BINARY:
            try:
                total = 0
                with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
                    for m in tf.getmembers()[:MAX_ZIP_ENTRIES]:
                        if not m.isfile() or m.size > MAX_BLOB_BYTES_TEXT:
                            continue
                        total += m.size
                        if total > MAX_ZIP_TOTAL_BYTES:
                            break
                        fobj = tf.extractfile(m)
                        if fobj is None:
                            continue
                        inner_bytes = fobj.read()
                        inner_src = f"{source}!{m.name}"
                        findings.extend(scan_text(_decode_text_best_effort(inner_bytes), inner_src, denylist))
                        findings.extend(scan_bytes_utf16(inner_bytes, inner_src, denylist))
            except Exception:
                findings.append(Finding(
                    tier="MANUAL", category="metadata", rule="archive_unreadable",
                    source=source, line=0,
                    masked_sample="Tar 包无法读取，需人工核查",
                ))
        return findings

    # Plain text / unknown binary
    sample_data = data[:MAX_BLOB_BYTES_TEXT]
    if b"\x00" in sample_data[:4096]:
        findings.extend(scan_bytes_utf16(sample_data, source, denylist))
        txt = sample_data.decode("utf-8", errors="ignore")
        findings.extend(scan_text(txt, source, denylist))
    else:
        findings.extend(scan_text(_decode_text_best_effort(sample_data), source, denylist))
    return findings


def _run_git(args: list[str], cwd: Path | None = None, text: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=text,
        encoding="utf-8" if text else None,
        errors="replace" if text else None,
        check=False,
    )


def _extract_added_lines(diff_text: str) -> dict[str, str]:
    """Return {file_path: joined_added_lines} from unified git diff."""
    by_file: dict[str, list[str]] = {}
    cur_file = "<diff>"
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:]
            by_file.setdefault(cur_file, [])
        elif line.startswith("+++ /dev/null"):
            cur_file = "<deleted>"
        elif line.startswith("+") and not line.startswith("+++"):
            if cur_file != "<deleted>":
                by_file.setdefault(cur_file, []).append(line[1:])
    return {k: "\n".join(v) for k, v in by_file.items() if v}


def _scan_git_blob(rev_path: str, label: str, denylist: Denylist) -> list[Finding]:
    res = _run_git(["show", rev_path])
    if res.returncode != 0:
        return []
    return scan_bytes(res.stdout, label, denylist)


def scan_staged(denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    # Scan added lines from staged diff
    diff_res = _run_git(["diff", "--cached", "--unified=0", "--no-color"], text=True)
    if diff_res.returncode != 0:
        raise RuntimeError(f"git diff --cached failed: {diff_res.stderr.strip()}")
    for fpath, added in _extract_added_lines(diff_res.stdout).items():
        findings.extend(scan_text(added, f"staged:{fpath}", denylist))

    # Also scan staged file names and staged binary/archive/image/pdf blobs
    names_res = _run_git(["diff", "--cached", "--name-only", "--diff-filter=ACMR", "-z"])
    if names_res.returncode == 0 and names_res.stdout:
        for raw_name in names_res.stdout.split(b"\x00"):
            if not raw_name:
                continue
            fname = raw_name.decode("utf-8", errors="replace")
            findings.extend(scan_text(fname, f"staged-path:{fname}", denylist))
            ext = Path(fname).suffix.lower()
            if ext in (ARCHIVE_EXTS | TAR_EXTS | IMAGE_EXTS | VIDEO_AUDIO_EXTS | PDF_EXTS | TEXT_IMAGE_EXTS):
                findings.extend(_scan_git_blob(f":{fname}", f"staged-blob:{fname}", denylist))
    return findings


def scan_range(rev_range: str, denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    # Commit metadata: hash, author name/email, committer name/email, subject + body
    log_res = _run_git(
        ["log", rev_range, "--format=%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%B%x1e"],
        text=True,
    )
    if log_res.returncode != 0:
        raise RuntimeError(f"git log {rev_range} failed: {log_res.stderr.strip()}")
    commit_shas: list[str] = []
    for rec in log_res.stdout.split("\x1e"):
        rec = rec.strip()
        if not rec:
            continue
        parts = rec.split("\x1f", 3)
        if len(parts) < 4:
            continue
        sha, author, committer, body = parts
        commit_shas.append(sha)
        short = sha[:10]
        findings.extend(scan_text(author, f"commit:{short}:author", denylist))
        findings.extend(scan_text(committer, f"commit:{short}:committer", denylist))
        findings.extend(scan_text(body, f"commit:{short}:message", denylist))

    # Branch/ref tip names touching the range? Scan HEAD commit diff per commit
    for sha in commit_shas:
        short = sha[:10]
        diff_res = _run_git(["show", sha, "--format=", "--unified=0", "--no-color"], text=True)
        if diff_res.returncode == 0:
            for fpath, added in _extract_added_lines(diff_res.stdout).items():
                findings.extend(scan_text(added, f"commit:{short}:{fpath}", denylist))
        names_res = _run_git(["diff-tree", "--no-commit-id", "--name-only", "-r", "--diff-filter=ACMR", "-z", sha])
        if names_res.returncode == 0 and names_res.stdout:
            for raw_name in names_res.stdout.split(b"\x00"):
                if not raw_name:
                    continue
                fname = raw_name.decode("utf-8", errors="replace")
                findings.extend(scan_text(fname, f"commit:{short}:path:{fname}", denylist))
                ext = Path(fname).suffix.lower()
                if ext in (ARCHIVE_EXTS | TAR_EXTS | IMAGE_EXTS | VIDEO_AUDIO_EXTS | PDF_EXTS | TEXT_IMAGE_EXTS):
                    findings.extend(_scan_git_blob(f"{sha}:{fname}", f"commit:{short}:blob:{fname}", denylist))
    return findings


def scan_all_history(denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    # Commit metadata across all refs
    log_res = _run_git(["log", "--all", "--format=%H%x1f%an <%ae>%x1f%cn <%ce>%x1f%B%x1e"], text=True)
    if log_res.returncode != 0:
        raise RuntimeError(f"git log --all failed: {log_res.stderr.strip()}")
    for rec in log_res.stdout.split("\x1e"):
        rec = rec.strip()
        if not rec:
            continue
        parts = rec.split("\x1f", 3)
        if len(parts) < 4:
            continue
        sha, author, committer, body = parts
        short = sha[:10]
        findings.extend(scan_text(author, f"history-commit:{short}:author", denylist))
        findings.extend(scan_text(committer, f"history-commit:{short}:committer", denylist))
        findings.extend(scan_text(body, f"history-commit:{short}:message", denylist))

    # Branch & tag names
    refs_res = _run_git(["for-each-ref", "--format=%(refname:short)"], text=True)
    if refs_res.returncode == 0:
        for refname in refs_res.stdout.splitlines():
            if refname.strip():
                findings.extend(scan_text(refname.strip(), f"ref:{refname.strip()}", denylist))

    # All unique blobs reachable from all refs
    objs_res = _run_git(["rev-list", "--all", "--objects"], text=True)
    if objs_res.returncode != 0:
        raise RuntimeError(f"git rev-list --all --objects failed: {objs_res.stderr.strip()}")
    seen: set[str] = set()
    for line in objs_res.stdout.splitlines():
        parts = line.split(" ", 1)
        oid = parts[0].strip()
        path_hint = parts[1].strip() if len(parts) > 1 else oid[:10]
        if not oid or oid in seen:
            continue
        seen.add(oid)
        type_res = _run_git(["cat-file", "-t", oid], text=True)
        if type_res.returncode != 0 or type_res.stdout.strip() != "blob":
            continue
        if path_hint:
            findings.extend(scan_text(path_hint, f"history-path:{path_hint}", denylist))
        size_res = _run_git(["cat-file", "-s", oid], text=True)
        if size_res.returncode == 0:
            try:
                if int(size_res.stdout.strip()) > MAX_BLOB_BYTES_BINARY:
                    continue
            except ValueError:
                pass
        blob_res = _run_git(["cat-file", "-p", oid])
        if blob_res.returncode == 0:
            findings.extend(scan_bytes(blob_res.stdout, f"history-blob:{oid[:10]}:{path_hint}", denylist))
    return findings


def scan_paths(paths: Iterable[str], denylist: Denylist) -> list[Finding]:
    findings: list[Finding] = []
    for raw_p in paths:
        p = Path(raw_p)
        if not p.exists():
            raise FileNotFoundError(f"Path not found: {p}")
        if p.is_file():
            findings.extend(scan_text(str(p.name), f"path-name:{p}", denylist))
            findings.extend(scan_bytes(p.read_bytes(), str(p), denylist))
        else:
            for root, dirs, files in os.walk(p):
                dirs[:] = [d for d in dirs if d not in SKIP_DIR_NAMES]
                for fname in files:
                    fpath = Path(root) / fname
                    findings.extend(scan_text(str(fpath.relative_to(p)), f"path-name:{fpath}", denylist))
                    try:
                        if fpath.stat().st_size > MAX_BLOB_BYTES_BINARY:
                            findings.append(Finding(
                                tier="MANUAL", category="metadata", rule="file_too_large",
                                source=str(fpath), line=0,
                                masked_sample="文件超过 25MB，未做全文扫描，需人工复核",
                            ))
                            continue
                        findings.extend(scan_bytes(fpath.read_bytes(), str(fpath), denylist))
                    except OSError as exc:
                        findings.append(Finding(
                            tier="MANUAL", category="metadata", rule="file_unreadable",
                            source=str(fpath), line=0,
                            masked_sample=f"文件无法读取：{exc}",
                        ))
    return findings


def scan_npm_pack(pkg_dir: str, denylist: Denylist) -> list[Finding]:
    p = Path(pkg_dir).resolve()
    if not p.is_dir():
        raise FileNotFoundError(f"Package directory not found: {p}")
    npm_cmd = "npm.cmd" if os.name == "nt" else "npm"
    res = subprocess.run(
        [npm_cmd, "pack", "--dry-run", "--json"],
        cwd=str(p),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"npm pack --dry-run --json failed: {res.stderr.strip()}")
    data = json.loads(res.stdout)
    entries: list[dict] = []
    if isinstance(data, list):
        entries = [x for x in data if isinstance(x, dict)]
    elif isinstance(data, dict):
        if "files" in data and isinstance(data["files"], list):
            entries = [data]
        else:
            entries = [v for v in data.values() if isinstance(v, dict) and "files" in v]
    if not entries:
        raise RuntimeError("Unexpected npm pack --json output")
    files = [item for entry in entries for item in entry.get("files", [])]
    findings: list[Finding] = []
    for item in files:
        rel = item.get("path")
        if not rel:
            continue
        target = p / rel
        if target.exists() and target.is_file():
            findings.extend(scan_text(rel, f"npm-path:{rel}", denylist))
            findings.extend(scan_bytes(target.read_bytes(), f"npm:{rel}", denylist))
    return findings


def scan_text_arg(source_arg: str, denylist: Denylist) -> list[Finding]:
    if source_arg == "-":
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        return scan_text(raw, "stdin", denylist)
    p = Path(source_arg)
    if not p.exists():
        raise FileNotFoundError(f"Text file not found: {p}")
    return scan_bytes(p.read_bytes(), str(p), denylist)


def _dedupe_findings(findings: list[Finding]) -> list[Finding]:
    seen: set[tuple[str, str, str, str, int, str]] = set()
    out: list[Finding] = []
    for f in findings:
        key = (f.tier, f.category, f.rule, f.source, f.line, f.masked_sample)
        if key not in seen:
            seen.add(key)
            out.append(f)
    tier_order = {"P0": 0, "SECRET": 1, "P1": 2, "P2": 3, "MANUAL": 4}
    out.sort(key=lambda x: (tier_order.get(x.tier, 9), x.source, x.line, x.rule))
    return out


def _print_report(findings: list[Finding], as_json: bool) -> None:
    if as_json:
        print(json.dumps([asdict(f) for f in findings], ensure_ascii=False, indent=2))
        return
    if not findings:
        print("CLEAN: 0 findings.")
        return
    print(f"BLOCK: {len(findings)} finding(s) require user confirmation before any public action.\n")
    print("| # | Tier | Category | Source | Line | Masked Sample |")
    print("|---|------|----------|--------|------|---------------|")
    for idx, f in enumerate(findings, start=1):
        src = f.source.replace("|", "\\|")
        samp = f.masked_sample.replace("|", "\\|")
        print(f"| {idx} | {f.tier} | {f.category} | `{src}` | {f.line} | {samp} |")


def _make_test_png(text_kv: tuple[str, str]) -> bytes:
    def _chunk(ctype: bytes, cdata: bytes) -> bytes:
        crc = zlib.crc32(ctype + cdata) & 0xFFFFFFFF
        return struct.pack(">I", len(cdata)) + ctype + cdata + struct.pack(">I", crc)

    sig = b"\x89PNG\r\n\x1a\n"
    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    text_chunk = _chunk(b"tEXt", text_kv[0].encode("latin1") + b"\x00" + text_kv[1].encode("latin1"))
    idat = _chunk(b"IDAT", zlib.compress(b"\x00\xff\x00\x00"))
    iend = _chunk(b"IEND", b"")
    return sig + ihdr + text_chunk + idat + iend


def run_self_test() -> int:
    errors: list[str] = []
    with tempfile.TemporaryDirectory(prefix="yq-pcc-selftest-") as tmp:
        root = Path(tmp)
        dl_path = root / "denylist.txt"
        allow_email = "allowed-ceshi-jia" + "@" + "gmail.com"
        dl_path.write_text(
            "# synthetic test denylist\n"
            "P0:测试人甲\n"
            "P1:Ceshi Jia\n"
            "P2:示例甲公司\n"
            "ALLOW:ceshi.jia.public@example.com\n"
            f"ALLOW:{allow_email}\n",
            encoding="utf-8",
        )
        dl = load_denylist(dl_path)

        # 1. Unicode escape match
        u_esc = "".join(rf"\u{ord(c):04x}" for c in "测试人甲")
        f1 = scan_text(f"name = '{u_esc}'", "u_esc.py", dl)
        if not any(f.tier == "P0" and "[DENYLIST:P0]" in f.masked_sample for f in f1):
            errors.append("Failed: Unicode escape P0 detection")
        if any("测试人甲" in json.dumps(asdict(f), ensure_ascii=False) for f in f1):
            errors.append("Failed: P0 literal leaked in output")

        # 2. URL-encoded match
        url_enc = urllib.parse.quote("测试人甲", encoding="utf-8")
        f2 = scan_text(f"https://example.test/q={url_enc}", "url.txt", dl)
        if not any(f.tier == "P0" for f in f2):
            errors.append("Failed: URL-encoded P0 detection")

        # 3. DOCX core.xml metadata
        docx_path = root / "sample.docx"
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("docProps/core.xml", "<dc:creator>Ceshi Jia</dc:creator>")
        f3 = scan_bytes(docx_path.read_bytes(), str(docx_path), dl)
        if not any(f.tier == "P1" and "core.xml" in f.source for f in f3):
            errors.append("Failed: DOCX core.xml P1 detection")

        # 4. PNG tEXt chunk + manual visual review
        png_path = root / "shot.png"
        png_path.write_bytes(_make_test_png(("Author", "Ceshi Jia")))
        f4 = scan_bytes(png_path.read_bytes(), str(png_path), dl)
        if not any(f.tier == "P1" and "#metadata" in f.source for f in f4):
            errors.append("Failed: PNG tEXt metadata detection")
        if not any(f.tier == "MANUAL" and f.rule == "manual_visual_review" for f in f4):
            errors.append("Failed: PNG manual visual review flag")

        # 5. Local path
        sample_path = "C:\\" + "Users\\" + "someperson\\project\\a.py"
        f5 = scan_text(sample_path, "issue.md", dl)
        if not any(f.rule == "local_user_path" for f in f5):
            errors.append("Failed: local user path detection")

        # 6. 20-digit invoice
        sample_inv = "25" + "123456" + "7890" + "12345678"
        f6 = scan_text(f"invoice={sample_inv}", "inv.json", dl)
        if not any(f.rule == "invoice_20digit" for f in f6):
            errors.append("Failed: 20-digit invoice detection")

        # 7. ALLOW suppression
        f7 = scan_text(f"contact {allow_email}", "readme.md", dl)
        if f7:
            errors.append(f"Failed: ALLOW suppression did not suppress hit: {f7}")

        # 8. guest-number & signed URL
        sample_folio = "G" + "#: " + "98765432"
        sample_url = "https://oss.example.test/doc.pdf?" + "OSSAccessKeyId" + "=ABC&" + "Signature" + "=XYZ"
        f8 = scan_text(f"{sample_folio} {sample_url}", "folio.txt", dl)
        rules8 = {f.rule for f in f8}
        if "guest_folio_gnum" not in rules8 or "signed_url" not in rules8:
            errors.append(f"Failed: G#: or signed_url detection: {rules8}")

        # 9. Clean sample passes
        f9 = scan_text("Use example.com and user@example.com with C:\\Users\\<user>\\app", "clean.md", dl)
        if f9:
            errors.append(f"Failed: clean sample produced false positives: {f9}")

        # 10. Missing denylist returns exit code 2 (fail-closed)
        missing_dl = root / "does-not-exist.txt"
        env = dict(os.environ)
        env[ENV_DENYLIST] = str(missing_dl)
        res = subprocess.run(
            [sys.executable, __file__, "--text", "-"],
            input="hello",
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
        if res.returncode != 2:
            errors.append(f"Failed: missing denylist exited {res.returncode}, expected 2")

    if errors:
        for e in errors:
            print(f"SELFTEST FAIL: {e}", file=sys.stderr)
        return 1
    print("SELFTEST PASS: 10/10 checks passed (including fail-closed exit code 2).")
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Fail-closed privacy & secret scanner for public-facing content.",
    )
    p.add_argument("--staged", action="store_true", help="Scan staged git diff and staged binary blobs")
    p.add_argument("--range", dest="rev_range", help="Scan git commit range A..B (metadata, messages, added lines, blobs)")
    p.add_argument("--all-history", action="store_true", help="Scan entire git history, refs, and all unique blobs")
    p.add_argument("--paths", nargs="+", help="Scan one or more files or directories")
    p.add_argument("--npm-pack", dest="npm_pack", help="Scan exact files included by `npm pack --dry-run --json`")
    p.add_argument("--text", help="Scan a text file or '-' for stdin (PR/Issue/comment/Release/Gist body)")
    p.add_argument("--denylist", help=f"Override denylist path (default: ${ENV_DENYLIST} or {DEFAULT_DENYLIST_PATH})")
    p.add_argument("--json", action="store_true", help="Output findings as JSON")
    p.add_argument("--self-test", action="store_true", help="Run built-in synthetic self-tests (no real denylist needed)")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.self_test:
        return run_self_test()

    if not any([args.staged, args.rev_range, args.all_history, args.paths, args.npm_pack, args.text]):
        parser.print_usage(sys.stderr)
        print("Error: specify at least one scan mode (--staged, --range, --all-history, --paths, --npm-pack, --text, or --self-test).", file=sys.stderr)
        return 2

    try:
        dl_path = resolve_denylist_path(args.denylist)
        denylist = load_denylist(dl_path)
    except Exception as exc:
        print(f"ERROR (fail-closed): {exc}", file=sys.stderr)
        return 2

    findings: list[Finding] = []
    try:
        if args.staged:
            findings.extend(scan_staged(denylist))
        if args.rev_range:
            findings.extend(scan_range(args.rev_range, denylist))
        if args.all_history:
            findings.extend(scan_all_history(denylist))
        if args.paths:
            findings.extend(scan_paths(args.paths, denylist))
        if args.npm_pack:
            findings.extend(scan_npm_pack(args.npm_pack, denylist))
        if args.text:
            findings.extend(scan_text_arg(args.text, denylist))
    except Exception as exc:
        print(f"ERROR (fail-closed): {exc}", file=sys.stderr)
        return 2

    deduped = _dedupe_findings(findings)
    _print_report(deduped, as_json=args.json)
    return 1 if deduped else 0


if __name__ == "__main__":
    raise SystemExit(main())
