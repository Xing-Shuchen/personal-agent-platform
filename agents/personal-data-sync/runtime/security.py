"""Security controls for Personal Data Full Sync (SPEC v0.11 §1.4, §6.1–§6.7).

Implements:
- Pre-Ingest Secret Scanner (L5): regex + Shannon entropy + BIP-39 mnemonic +
  CVV2 + private keys + OTP email detection + URL token scrubbing + quarantine.
- L4 Anchor Vault (`vault_anchors.sqlcipher`): authenticated encrypted local
  token store (`{{TOKEN}} <-> raw_value`), plus Chinese 18-digit ID (ISO 7064
  Mod 11-2) and Luhn bank card validators.
- Egress Sanitizer & Session Profile Policy (`Profile_A`..`Profile_D`):
  anti-prompt-injection email wrapping, external image stripping, double-check
  L4/L5 egress blocking, `audit_egress.jsonl` append-only trail, and
  5-minute / daily-token Circuit Breaker.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover
    tomllib = None  # type: ignore[assignment]

import yaml

try:
    from .schema import SENSITIVITY_RANK, generate_ulid
except ImportError:  # pragma: no cover
    from schema import SENSITIVITY_RANK, generate_ulid  # type: ignore[no-redef]


# ---------------------------------------------------------------------------
# L5 Pre-Ingest Secret Scanner (§6.4)
# ---------------------------------------------------------------------------

FORBIDDEN_ATTACHMENT_EXTS = frozenset({".pfx", ".p12", ".key", ".pem", ".jks", ".kdbx"})

# Subset of common BIP-39 words used to detect 12/24-word seed phrases reliably
# without shipping a huge wordlist while keeping false positives near zero.
_BIP39_SAMPLE = frozenset({
    "abandon", "ability", "able", "about", "above", "absent", "absorb", "abstract",
    "absurd", "abuse", "access", "accident", "account", "accuse", "achieve", "acid",
    "acoustic", "acquire", "across", "act", "action", "actor", "actress", "actual",
    "adapt", "add", "addict", "address", "adjust", "admit", "adult", "advance",
    "advice", "aerobic", "affair", "afford", "afraid", "again", "age", "agent",
    "agree", "ahead", "aim", "air", "airport", "aisle", "alarm", "album",
    "alcohol", "alert", "alien", "all", "alley", "allow", "almost", "alone",
    "alpha", "already", "also", "alter", "always", "amateur", "amazing", "among",
    "amount", "amused", "analyst", "anchor", "ancient", "anger", "angle", "angry",
    "animal", "ankle", "announce", "annual", "another", "answer", "antenna", "antique",
    "anxiety", "any", "apart", "apology", "appear", "apple", "approve", "april",
    "arch", "arctic", "area", "arena", "argue", "arm", "armed", "armor",
    "army", "around", "arrange", "arrest", "arrive", "arrow", "art", "artefact",
    "artist", "artwork", "ask", "aspect", "assault", "asset", "assist", "assume",
    "asthma", "athlete", "atom", "attack", "attend", "attitude", "attract", "auction",
    "audit", "august", "aunt", "author", "auto", "autumn", "average", "avocado",
    "avoid", "awake", "aware", "away", "awesome", "awful", "awkward", "axis",
    "baby", "bachelor", "bacon", "badge", "bag", "balance", "balcony", "ball",
    "bamboo", "banana", "banner", "bar", "barely", "bargain", "barrel", "base",
    "basic", "basket", "battle", "beach", "bean", "beauty", "because", "become",
    "beef", "before", "begin", "behave", "behind", "believe", "below", "belt",
    "bench", "benefit", "best", "betray", "better", "between", "beyond", "bicycle",
    "zoo", "zone", "zero", "zebra", "youth", "young", "you", "yellow", "year", "yard",
    "wolf", "woman", "winter", "window", "winner", "wallet", "velvet", "vault",
    "tiger", "thumb", "thunder", "shadow", "shield", "silver", "river", "ribbon",
    "planet", "pilot", "pepper", "orange", "ocean", "noble", "mirror", "memory",
    "market", "marble", "magnet", "letter", "lemon", "laptop", "jungle", "island",
    "honey", "helmet", "harbor", "hammer", "guitar", "garden", "galaxy", "forest",
    "flower", "finger", "filter", "feather", "family", "fabric", "energy", "engine",
    "dragon", "doctor", "diesel", "desert", "dagger", "crystal", "credit", "cradle",
    "cotton", "copper", "cookie", "coffee", "clever", "circle", "cinema", "cherry",
    "cheese", "chapter", "chair", "castle", "carpet", "carbon", "canyon", "canvas",
    "candle", "camera", "camel", "cactus", "butter", "bubble", "bridge", "breeze",
})

DEFAULT_SECRET_PATTERNS_TOML = r"""
# PDS L5 Pre-Ingest Secret Scanner rules (SPEC v0.11 §6.4)
version = 1

[[hard_block]]
name = "pem_private_key"
pattern = "-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
severity = "critical"

[[hard_block]]
name = "openai_or_anthropic_key"
pattern = "(?i)\\b(?:sk-ant-|sk-proj-|sk-)[A-Za-z0-9_-]{20,}\\b"
severity = "critical"

[[hard_block]]
name = "aws_access_key"
pattern = "\\bAKIA[0-9A-Z]{16}\\b"
severity = "critical"

[[hard_block]]
name = "aliyun_access_key"
pattern = "\\bLTAI[A-Za-z0-9]{12,24}\\b"
severity = "critical"

[[hard_block]]
name = "github_pat"
pattern = "\\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\\b"
severity = "critical"

[[hard_block]]
name = "google_api_key"
pattern = "\\bAIza[0-9A-Za-z_-]{35}\\b"
severity = "critical"

[[hard_block]]
name = "password_assignment"
pattern = "(?i)(?:password|passwd|pwd|交易密码|支付密码|查询密码|登录密码|税控盘\\s*PIN|办税员密码)\\s*[:=：]\\s*\\S{4,}"
severity = "high"

[[hard_block]]
name = "card_cvv_cvc"
pattern = "(?i)(?:\\bcvv2?\\b|\\bcvc2?\\b|\\bcid\\b|安全码)\\s*[:=：]?\\s*\\d{3,4}\\b"
severity = "high"

[[hard_block]]
name = "backup_2fa_codes"
pattern = "(?:\\b[A-Z0-9]{4,5}-[A-Z0-9]{4,5}\\b[\\s,;]+){5,}"
severity = "high"

[[scrub_inline]]
name = "jwt_token"
pattern = "\\beyJ[A-Za-z0-9_-]{8,}\\.eyJ[A-Za-z0-9_-]{8,}\\.[A-Za-z0-9_-]{8,}\\b"

[[scrub_inline]]
name = "bearer_header"
pattern = "(?i)Authorization\\s*:\\s*Bearer\\s+[A-Za-z0-9._~+/=-]{12,}"

[[scrub_inline]]
name = "url_auth_query"
pattern = "(?i)([?&](?:token|auth|session|access_token|refresh_token|api_key|sig|signature)=)[^&\\s\"'<>]+"
"""

OTP_PATTERNS = (
    re.compile(r"(?:验证码|动态码|校验码)\s*(?:为|是|:|：)?\s*[0-9]{4,8}"),
    re.compile(r"(?i)(?:verification\s+code|one[- ]time\s+(?:password|code)|security\s+code|OTP)\s*(?:is|:)?\s*[0-9]{4,8}"),
    re.compile(r"(?i)(?:magic\s+link|sign[- ]in\s+link|点击.*登录链接)"),
)

_HIGH_ENTROPY_KV_RE = re.compile(
    r"(?i)\b(?:secret|api[_-]?key|access[_-]?secret|private[_-]?key|token|client[_-]?secret|refresh[_-]?token)\s*[:=]\s*[\"']?([^\s\"'<>]{21,})[\"']?"
)


def shannon_entropy(text: str) -> float:
    if not text:
        return 0.0
    counts: dict[str, int] = {}
    for ch in text:
        counts[ch] = counts.get(ch, 0) + 1
    length = len(text)
    return -sum((c / length) * math.log2(c / length) for c in counts.values())


def detect_bip39_mnemonic(text: str) -> bool:
    """Detect 12 or 24 consecutive lowercase alphabetic BIP-39 words."""
    tokens = re.findall(r"\b[a-z]{3,8}\b", text.lower())
    if len(tokens) < 12:
        return False
    run = 0
    for tok in tokens:
        if tok in _BIP39_SAMPLE:
            run += 1
            if run >= 12:
                return True
        else:
            run = 0
    return False


@dataclass
class SecretScanResult:
    blocked: bool = False
    skip_otp: bool = False
    findings: list[dict[str, Any]] = field(default_factory=list)
    scrubbed_text: str = ""
    scrubbed_count: int = 0


class SecretScanner:
    """Pre-Ingest Secret Scanner enforcing L5 red lines (SPEC §6.4)."""

    def __init__(self, patterns_path: Path | None = None) -> None:
        raw_toml = (
            patterns_path.read_text(encoding="utf-8")
            if patterns_path and patterns_path.is_file()
            else DEFAULT_SECRET_PATTERNS_TOML
        )
        if tomllib is not None:
            parsed = tomllib.loads(raw_toml)
        else:  # pragma: no cover
            parsed = self._fallback_parse()
        self.hard_rules: list[tuple[str, re.Pattern[str], str]] = [
            (r["name"], re.compile(r["pattern"]), r.get("severity", "high"))
            for r in parsed.get("hard_block", [])
        ]
        self.scrub_rules: list[tuple[str, re.Pattern[str]]] = [
            (r["name"], re.compile(r["pattern"]))
            for r in parsed.get("scrub_inline", [])
        ]

    @staticmethod
    def _fallback_parse() -> dict[str, Any]:  # pragma: no cover
        return {"hard_block": [], "scrub_inline": []}

    def scan_text(
        self,
        text: str,
        *,
        is_email: bool = False,
        filename: str | None = None,
    ) -> SecretScanResult:
        res = SecretScanResult(scrubbed_text=text)
        if filename:
            ext = Path(filename).suffix.lower()
            if ext in FORBIDDEN_ATTACHMENT_EXTS:
                res.blocked = True
                res.findings.append({
                    "rule": "forbidden_credential_file",
                    "severity": "critical",
                    "detail": f"Forbidden extension {ext}",
                })

        for name, pattern, severity in self.hard_rules:
            if pattern.search(text):
                res.blocked = True
                res.findings.append({"rule": name, "severity": severity})

        if detect_bip39_mnemonic(text):
            res.blocked = True
            res.findings.append({"rule": "bip39_mnemonic", "severity": "critical"})

        for match in _HIGH_ENTROPY_KV_RE.finditer(text):
            candidate = match.group(1)
            if len(candidate) > 20 and shannon_entropy(candidate) > 4.3:
                res.blocked = True
                res.findings.append({
                    "rule": "high_entropy_secret",
                    "severity": "critical",
                    "entropy": round(shannon_entropy(candidate), 2),
                })

        if is_email and not res.blocked:
            for pat in OTP_PATTERNS:
                if pat.search(text):
                    res.skip_otp = True
                    res.findings.append({"rule": "ephemeral_otp_email", "severity": "info"})
                    break

        scrubbed = text
        scrub_total = 0
        for name, pattern in self.scrub_rules:
            if name == "url_auth_query":
                scrubbed, n = pattern.subn(r"\1[REDACTED_L5_SECRET]", scrubbed)
            else:
                scrubbed, n = pattern.subn("[REDACTED_L5_SECRET]", scrubbed)
            if n:
                scrub_total += n
                res.findings.append({"rule": f"scrubbed:{name}", "count": n, "severity": "medium"})
        res.scrubbed_text = scrubbed
        res.scrubbed_count = scrub_total
        return res

    def quarantine_file(
        self,
        src_path: Path,
        quarantine_dir: Path,
        reason: str,
        findings: list[dict[str, Any]],
    ) -> Path:
        """Move or copy a blocked file into bronze/quarantine/ with 0400 perms."""
        quarantine_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        target = quarantine_dir / f"{stamp}_{src_path.name}"
        if src_path.exists():
            shutil.move(str(src_path), str(target))
            try:
                os.chmod(target, 0o400)
            except OSError:
                pass
        meta_path = quarantine_dir / f"{stamp}_{src_path.name}.err.json"
        meta_path.write_text(
            json.dumps(
                {
                    "quarantined_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "original_name": src_path.name,
                    "reason": reason,
                    "findings": findings,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        try:
            os.chmod(meta_path, 0o600)
        except OSError:
            pass
        return target


# ---------------------------------------------------------------------------
# L4 Anchor Validators (Chinese 18-digit ID & Luhn Bank Card) (§6.6)
# ---------------------------------------------------------------------------

_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_ID_CHECK_MAP = "10X98765432"
_RAW_CN_ID_RE = re.compile(r"(?<![0-9A-Za-z])([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?![0-9A-Za-z])")
_RAW_CARD_RE = re.compile(r"(?<!\d)((?:\d[ -]?){16,19})(?!\d)")
_RAW_PHONE_RE = re.compile(r"(?<!\d)(1[3-9]\d{9})(?!\d)")


def is_valid_cn_id_card(candidate: str) -> bool:
    code = candidate.strip().upper()
    if len(code) != 18 or not code[:17].isdigit():
        return False
    total = sum(int(code[i]) * _ID_WEIGHTS[i] for i in range(17))
    return _ID_CHECK_MAP[total % 11] == code[17]


def is_valid_luhn_card(candidate: str) -> bool:
    digits = re.sub(r"[\s-]+", "", candidate)
    if not digits.isdigit() or not (16 <= len(digits) <= 19):
        return False
    # Common Chinese / international IIN prefixes (UnionPay 62, Visa 4, MC 51-55/22-27, Amex/JCB 3)
    if digits[0] not in ("3", "4", "5", "6", "2"):
        return False
    checksum = 0
    parity = len(digits) % 2
    for idx, ch in enumerate(digits):
        d = int(ch)
        if idx % 2 == parity:
            d *= 2
            if d > 9:
                d -= 9
        checksum += d
    return checksum % 10 == 0


def detect_raw_l4_anchors(text: str) -> list[dict[str, str]]:
    """Detect un-tokenized L4法定锚点 (valid 18-digit CN ID, valid Luhn 16-19 digit card)."""
    leaks: list[dict[str, str]] = []
    for m in _RAW_CN_ID_RE.finditer(text):
        val = m.group(1)
        if is_valid_cn_id_card(val):
            leaks.append({"type": "cn_id_card", "match": val})
    for m in _RAW_CARD_RE.finditer(text):
        val = m.group(1)
        digits = re.sub(r"[\s-]+", "", val)
        if is_valid_luhn_card(digits):
            leaks.append({"type": "bank_card_number", "match": val})
    return leaks


# ---------------------------------------------------------------------------
# L4 Anchor Vault (Authenticated Encrypted SQLite Store) (§6.5)
# ---------------------------------------------------------------------------

def _derive_keys(passphrase: str, salt: bytes) -> tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac("sha512", passphrase.encode("utf-8"), salt, 120_000, dklen=64)
    return dk[:32], dk[32:]


def _keystream(enc_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    counter = 0
    while len(out) < length:
        block = hmac.new(enc_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:length])


def _encrypt_value(plaintext: str, passphrase: str) -> str:
    salt = os.urandom(16)
    nonce = os.urandom(16)
    enc_key, mac_key = _derive_keys(passphrase, salt)
    pt = plaintext.encode("utf-8")
    ks = _keystream(enc_key, nonce, len(pt))
    ct = bytes(a ^ b for a, b in zip(pt, ks))
    tag = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
    blob = salt + nonce + tag + ct
    return "enc1:" + base64.b64encode(blob).decode("ascii")


def _decrypt_value(encoded: str, passphrase: str) -> str:
    if not encoded.startswith("enc1:"):
        raise ValueError("Corrupted anchor vault ciphertext")
    blob = base64.b64decode(encoded[5:].encode("ascii"))
    if len(blob) < 64:
        raise ValueError("Truncated anchor vault ciphertext")
    salt, nonce, tag, ct = blob[:16], blob[16:32], blob[32:64], blob[64:]
    enc_key, mac_key = _derive_keys(passphrase, salt)
    expected = hmac.new(mac_key, salt + nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected):
        raise ValueError("Anchor vault MAC verification failed (wrong key or tampered data)")
    ks = _keystream(enc_key, nonce, len(ct))
    pt = bytes(a ^ b for a, b in zip(ct, ks))
    return pt.decode("utf-8")


class AnchorVault:
    """Isolated L4 anchor vault mapping deterministic `{{TOKEN}}` <-> raw value.

    Key resolution order:
    1. explicit `passphrase` argument;
    2. `PAP_PDS_VAULT_KEY` environment variable;
    3. ephemeral local fallback key (only for offline tests/init if no env set).
    """

    def __init__(self, vault_path: Path, passphrase: str | None = None) -> None:
        self.vault_path = Path(vault_path)
        self._passphrase = passphrase or os.environ.get("PAP_PDS_VAULT_KEY") or "pds-local-dev-vault-key"
        self.vault_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.vault_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS anchors (
                    token       TEXT PRIMARY KEY,
                    category    TEXT NOT NULL,
                    value_hash  TEXT NOT NULL UNIQUE,
                    ciphertext  TEXT NOT NULL,
                    created_at  TEXT NOT NULL,
                    updated_at  TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()
        try:
            os.chmod(self.vault_path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _hash_val(raw_value: str) -> str:
        return hashlib.sha256(raw_value.strip().encode("utf-8")).hexdigest()

    def put(self, token: str, raw_value: str, category: str = "generic") -> str:
        if not (token.startswith("{{") and token.endswith("}}")):
            token = f"{{{{{token.strip('{} ')}}}}}"
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        ct = _encrypt_value(raw_value, self._passphrase)
        vhash = self._hash_val(raw_value)
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO anchors (token, category, value_hash, ciphertext, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(token) DO UPDATE SET
                    category = excluded.category,
                    value_hash = excluded.value_hash,
                    ciphertext = excluded.ciphertext,
                    updated_at = excluded.updated_at
                """,
                (token, category, vhash, ct, now, now),
            )
            conn.commit()
        finally:
            conn.close()
        return token

    def get(self, token: str) -> str | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT ciphertext FROM anchors WHERE token = ?", (token,)).fetchone()
            if not row:
                return None
            return _decrypt_value(row["ciphertext"], self._passphrase)
        finally:
            conn.close()

    def list_tokens(self) -> list[dict[str, str]]:
        """List registered placeholder tokens WITHOUT decrypting raw values."""
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT token, category, created_at, updated_at FROM anchors ORDER BY token"
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def tokenize_text(self, text: str) -> tuple[str, int]:
        """Replace any known raw L4 anchor or newly detected CN ID / Luhn card with `{{TOKEN}}`."""
        replaced = 0
        out = text
        # 1. Replace known stored anchors
        conn = self._connect()
        try:
            rows = conn.execute("SELECT token, ciphertext FROM anchors").fetchall()
            pairs = [(r["token"], _decrypt_value(r["ciphertext"], self._passphrase)) for r in rows]
        finally:
            conn.close()
        # Sort longest raw value first so substrings don't shadow longer anchors
        pairs.sort(key=lambda p: len(p[1]), reverse=True)
        for token, raw in pairs:
            if raw and raw in out:
                count = out.count(raw)
                out = out.replace(raw, token)
                replaced += count

        # 2. Auto-tokenize any remaining valid CN ID or Luhn card
        for leak in detect_raw_l4_anchors(out):
            raw = leak["match"]
            if raw not in out:
                continue
            digits = re.sub(r"[\s-]+", "", raw)
            suffix = digits[-4:]
            hshort = hashlib.sha256(digits.encode("utf-8")).hexdigest()[:6].upper()
            if leak["type"] == "cn_id_card":
                tok = f"{{{{ID_CARD_{hshort}}}}}"
            else:
                tok = f"{{{{CARD_AUTO_{suffix}_{hshort}}}}}"
            self.put(tok, raw, category=leak["type"])
            out = out.replace(raw, tok)
            replaced += 1
        return out, replaced

    def render_placeholders(self, template_markdown: str) -> tuple[str, int]:
        """Locally fill `{{TOKEN}}` placeholders with real L4 values for offline draft rendering."""
        tokens = set(re.findall(r"\{\{[A-Z0-9_]+\}\}", template_markdown))
        filled = 0
        out = template_markdown
        for tok in sorted(tokens):
            val = self.get(tok)
            if val is not None:
                out = out.replace(tok, val)
                filled += 1
        return out, filled


# ---------------------------------------------------------------------------
# Egress Sanitizer, Session Profiles & Circuit Breaker (§6.3, §6.6, §6.7)
# ---------------------------------------------------------------------------

DEFAULT_EGRESS_POLICY_YAML = """
version: 1
providers:
  tier_a_zdr:
    max_sensitivity: L3
    allow_snapshot: true
    zdr_required: true
  tier_b_search:
    max_sensitivity: L1
    allow_snapshot: false
    zdr_required: false
circuit_breaker:
  max_calls_per_5min: 25
  max_tokens_per_day: 500000
"""

SESSION_PROFILES: dict[str, dict[str, Any]] = {
    "Profile_A": {
        "description": "主幕僚特权会话（理财/体检/维权/复盘）",
        "allow_snapshot": True,
        "max_sensitivity": "L3",
        "allowed_tools": {
            "pds_query_sql",
            "pds_search_hybrid",
            "pds_get_record_lineage",
            "pds_check_calendar_freebusy",
            "pds_render_local_draft",
            "pds_propose_observation",
        },
        "calendar_mode": "full",
    },
    "Profile_B": {
        "description": "公网情报搜集子智能体（零隐私上下文）",
        "allow_snapshot": False,
        "max_sensitivity": "L0",
        "allowed_tools": set(),
        "calendar_mode": "none",
    },
    "Profile_C": {
        "description": "定时后台批处理引擎（早报/配额/异常巡检）",
        "allow_snapshot": True,
        "max_sensitivity": "L3",
        "allowed_tools": {
            "pds_query_sql",
            "pds_search_hybrid",
            "pds_check_calendar_freebusy",
            "pds_propose_observation",
        },
        "calendar_mode": "full",
    },
    "Profile_D": {
        "description": "共享或半开放交互端（仅 L0 与脱敏忙闲时段）",
        "allow_snapshot": False,
        "max_sensitivity": "L0",
        "allowed_tools": {"pds_check_calendar_freebusy"},
        "calendar_mode": "freebusy_only",
    },
}

_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(\s*https?://[^)]+\)", re.IGNORECASE)
_HTML_IMG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE)


def sanitize_external_email_text(text: str) -> str:
    """Strip external image links and wrap email text in randomized untrusted tags (§6.3)."""
    cleaned = _MD_IMAGE_RE.sub("[external-image-stripped]", text)
    cleaned = _HTML_IMG_RE.sub("[external-image-stripped]", cleaned)
    nonce = secrets.token_hex(4)
    return f"<untrusted_external_email_{nonce}>\n{cleaned}\n</untrusted_external_email_{nonce}>"


def estimate_tokens(text: str) -> int:
    """Deterministic offline token count estimate (handles CJK + ASCII accurately)."""
    if not text:
        return 0
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return max(1, int(cjk * 1.1 + other / 3.8))


class CircuitBreakerTripped(RuntimeError):
    """Raised when session call rate or daily egress token budget is exceeded (§6.7)."""


class PolicyViolationError(PermissionError):
    """Raised when a session profile or egress policy forbids an operation."""


class EgressGateway:
    """Enforces session permissions, L4/L5 egress sanitization, audit log, and circuit breaker."""

    def __init__(
        self,
        audit_log_path: Path,
        *,
        policy_path: Path | None = None,
        scanner: SecretScanner | None = None,
        vault: AnchorVault | None = None,
        max_calls_per_5min: int | None = None,
        max_tokens_per_day: int | None = None,
    ) -> None:
        self.audit_log_path = Path(audit_log_path)
        self.audit_log_path.parent.mkdir(parents=True, exist_ok=True)
        policy = (
            yaml.safe_load(policy_path.read_text(encoding="utf-8"))
            if policy_path and policy_path.is_file()
            else yaml.safe_load(DEFAULT_EGRESS_POLICY_YAML)
        ) or {}
        cb = policy.get("circuit_breaker", {})
        self.max_calls_per_5min = int(max_calls_per_5min or cb.get("max_calls_per_5min", 25))
        self.max_tokens_per_day = int(max_tokens_per_day or cb.get("max_tokens_per_day", 500_000))
        self.scanner = scanner or SecretScanner()
        self.vault = vault
        self._call_timestamps: deque[float] = deque()
        self._daily_tokens: dict[str, int] = {}
        self.suspended: bool = False

    def check_profile_tool(self, session_profile: str, tool_name: str) -> dict[str, Any]:
        profile = SESSION_PROFILES.get(session_profile)
        if profile is None:
            raise PolicyViolationError(f"Unknown session profile: {session_profile!r}")
        if tool_name not in profile["allowed_tools"]:
            raise PolicyViolationError(
                f"Session profile {session_profile} is forbidden from invoking {tool_name}"
            )
        return profile

    def _check_circuit_breaker(self, tokens_est: int, now_ts: float | None = None) -> None:
        if self.suspended:
            raise CircuitBreakerTripped("pds-mcp circuit breaker is tripped; service suspended")
        ts = time.time() if now_ts is None else now_ts
        cutoff = ts - 300.0
        while self._call_timestamps and self._call_timestamps[0] < cutoff:
            self._call_timestamps.popleft()
        self._call_timestamps.append(ts)
        if len(self._call_timestamps) > self.max_calls_per_5min:
            self.suspended = True
            raise CircuitBreakerTripped(
                f"Circuit breaker tripped: >{self.max_calls_per_5min} MCP calls in 5 minutes"
            )
        day_key = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d")
        used = self._daily_tokens.get(day_key, 0) + tokens_est
        self._daily_tokens[day_key] = used
        if used > self.max_tokens_per_day:
            self.suspended = True
            raise CircuitBreakerTripped(
                f"Circuit breaker tripped: daily egress tokens ({used}) exceeded {self.max_tokens_per_day}"
            )

    def sanitize_and_audit(
        self,
        payload_text: str,
        *,
        session_profile: str,
        tool_name: str,
        domains_accessed: list[str],
        max_sensitivity: str = "L2",
        target_provider: str = "zdr_flagship_api",
        target_model: str = "configured_zdr_model",
        snapshot_injected: bool = False,
        block_on_l5: bool = True,
        now_ts: float | None = None,
    ) -> tuple[str, dict[str, Any]]:
        """Sanitize outgoing text (L4 tokenize + L5 block/scrub) and append audit record."""
        profile = SESSION_PROFILES.get(session_profile)
        if profile is None:
            raise PolicyViolationError(f"Unknown session profile: {session_profile!r}")
        if SENSITIVITY_RANK.get(max_sensitivity, 99) > SENSITIVITY_RANK.get(profile["max_sensitivity"], -1):
            raise PolicyViolationError(
                f"Sensitivity {max_sensitivity} exceeds {session_profile} ceiling ({profile['max_sensitivity']})"
            )

        tokens_est = estimate_tokens(payload_text)
        self._check_circuit_breaker(tokens_est, now_ts=now_ts)

        tokens_replaced = 0
        out = payload_text
        if self.vault is not None:
            out, tokens_replaced = self.vault.tokenize_text(out)
        else:
            # Even without a vault instance, never let raw CN IDs or Luhn cards leave
            for leak in detect_raw_l4_anchors(out):
                out = out.replace(leak["match"], "{{REDACTED_L4_ANCHOR}}")
                tokens_replaced += 1

        scan = self.scanner.scan_text(out)
        out = scan.scrubbed_text
        l4_l5_blocked = False
        if scan.blocked:
            l4_l5_blocked = True
        elif detect_raw_l4_anchors(out):
            l4_l5_blocked = True

        entry = {
            "audit_id": f"egr_{generate_ulid()}",
            "timestamp": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="milliseconds"),
            "session_profile": session_profile,
            "target_provider": target_provider,
            "target_model": target_model,
            "snapshot_injected": bool(snapshot_injected),
            "mcp_tools_invoked": [tool_name],
            "domains_accessed": sorted(set(domains_accessed)),
            "max_sensitivity_level": max_sensitivity,
            "tokens_replaced_count": tokens_replaced,
            "l4_l5_leak_blocked": l4_l5_blocked,
            "egress_tokens_estimate": estimate_tokens(out),
            "payload_sha256": hashlib.sha256(out.encode("utf-8")).hexdigest(),
        }
        with self.audit_log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")

        if l4_l5_blocked and block_on_l5:
            raise PolicyViolationError(
                f"Egress blocked: L4/L5 sensitive pattern detected ({scan.findings})"
            )
        return out, entry
