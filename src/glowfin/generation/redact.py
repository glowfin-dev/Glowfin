"""Masking secrets in code excerpts before they are sent to a hosted LLM.

Code that answers a question can contain real credentials: a committed key in a config file, a
test fixture with a live token, a private key. Excerpts bound for a hosted provider pass through
:func:`redact_text` first. A recognised secret is replaced on its own line, so line numbers (and
therefore citations, which are validated against the file on disk) are unchanged.

Precision matters as much as recall here: masking ordinary code such as
``api_key = settings.OPENAI_API_KEY`` would hide exactly what a question is about. So beyond
well-known key formats, only *literal* values that look random are masked: a quoted string, or
an unquoted value in a file where values aren't quoted (YAML, ``.env``, shell).
"""

from __future__ import annotations

import dataclasses
import math
import re
from collections import Counter
from collections.abc import Iterable

from glowfin.generation.prompt import ContextExcerpt

MASK = "[REDACTED]"

# Credentials with a distinctive, documented shape. Order matters only for readability.
_KNOWN_FORMATS = re.compile(
    r"""
    \b(?:AKIA|ASIA)[0-9A-Z]{16}\b                     # AWS access key id
  | \bgh[pousr]_[A-Za-z0-9]{36,255}\b                 # GitHub tokens
  | \bgithub_pat_[A-Za-z0-9_]{60,255}\b               # GitHub fine-grained tokens
  | \bglpat-[A-Za-z0-9_-]{20,}\b                      # GitLab
  | \bxox[abposr]-[A-Za-z0-9-]{10,}\b                 # Slack
  | \b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b          # Stripe
  | \bsk-ant-[A-Za-z0-9_-]{20,}                       # Anthropic
  | \bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{32,} # OpenAI
  | \bgsk_[A-Za-z0-9]{20,}\b                          # Groq
  | \bAIza[0-9A-Za-z_-]{35}\b                         # Google API key
  | \bhf_[A-Za-z0-9]{30,}\b                           # Hugging Face
  | \bnpm_[A-Za-z0-9]{36}\b                           # npm
  | \bpypi-[A-Za-z0-9_-]{50,}                         # PyPI
  | \bSG\.[A-Za-z0-9_-]{16,}\.[A-Za-z0-9_-]{32,}     # SendGrid
  | \bGOCSPX-[A-Za-z0-9_-]{20,}                       # Google OAuth client secret
  | \bhooks\.slack\.com/services/T\w+/B\w+/\w{16,}   # Slack webhook (the address is the key)
  | \beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}  # JWT
    """,
    re.VERBOSE,
)

# A name that sounds secret, unless its last word says it only describes one (`token_url`,
# `secretName`) or it is about a tokenizer.
_NAME = r"""
    [\w.-]{0,60}(?:password|passwd|secret|token(?!i[sz])|api[_-]?key|access[_-]?key|account[_-]?key
              |private[_-]?key|client[_-]?secret)[\w-]{0,60}
"""
_DESCRIBES = re.compile(
    r"(?:[_-]|(?<=[a-z0-9])(?=[A-Z]))"
    r"(?:name|ur[il]|endpoint|path|file|dir|type|kind|env|var|prefix|suffix|header|field|label|"
    r"annotation|class|format|pattern|regex|model|ref|version|algorithm|provider|scope|issuer|audience)s?$",
    re.IGNORECASE,
)
_QUOTED = r"""(?P<quote>["']{3}|["'`])(?P<value>[^"'`\s]{16,})(?P=quote)"""
_WRAPPERS = (
    r"(?:Some(?:\(\s*|\s+)"
    r"|String::from\(\s*"
    r"|Optional\.of(?:Nullable)?\(\s*"
    r"|new\s+\w+\(\s*)"
)
_STRING_PREFIX = r"(?:(?:br|rb|r)\#+|br|rb|[bru]|[@$\#]+)"
_VALUE_PREFIX = rf"{_WRAPPERS}{{0,3}}{_STRING_PREFIX}?"
_TYPE = r"""(?::\s*[&*\w](?:[\w.&*<>\[\]|? ]|(?<=[&<])'(?=\w)|,(?!\s*["']?[\w-]+["']?\??\s*[:=]))*?|\s[*\w][\w.*\[\]?]*)?"""  # `: str`, ` string`
_ASSIGN = r"(?:=>|->|:=|=|:)"
_SECRET_LITERAL = re.compile(
    rf"""
    (?P<head>(?<![\w.-])(?P<name>{_NAME})
      (?:
        ["']?\]?\s*                                      # "api_key": / config["api_key"] =
        {_TYPE}\s*{_ASSIGN}\s*{_VALUE_PREFIX}
      | ["']\s*,\s*{_VALUE_PREFIX}                       # getenv("API_KEY", "...")
      | ["']\s+to\s+                                     # "password" to "..." (Kotlin)
      | ["']\s+value\s*=\s*                              # <add key="ApiKey" value="..."/>
      )
    )
    {_QUOTED}
    """,
    re.VERBOSE | re.IGNORECASE,
)
# What can stand before a fallback: names, calls, subscripts and strings, and earlier fallbacks.
# There is no `;`, `=` or bare comma, so the match stays inside one value, and its length is capped
# to keep long lines fast.
_FALLBACK = r"""
    (?:
        [\w$.!\s]|\?\.|::|->|\|\||\?\?|\?:
      | \((?:[^()]|\([^()]{0,100}\)){0,100}+\)            # a call, with one call inside it
      | \[[^\[\]]{0,100}\]
      | "[^"]{0,100}"|'[^']{0,100}'
    ){1,100}?
    (?:\|\||\?\?|\?:|\bor\b)\s*
"""
# `api_key = os.getenv("API_KEY") or "..."`. Separate from `_SECRET_LITERAL`, and run after it, so
# that both values in `os.getenv("API_KEY", "...") or "..."` are masked.
_SECRET_FALLBACK = re.compile(
    rf"""
    (?P<head>(?<![\w.-])(?P<name>{_NAME})
      ["']?\]?\s*{_TYPE}\s*{_ASSIGN}\s*{_FALLBACK}{_WRAPPERS}{{0,3}}{_STRING_PREFIX}?
    )
    {_QUOTED}
    """,
    re.VERBOSE | re.IGNORECASE,
)
_ELIXIR_SECRET = re.compile(
    rf"""
    (?P<head>(?<!\w)[@:](?P<name>{_NAME})(?:\s*,\s*|\s+)){_QUOTED}
    """,
    re.VERBOSE | re.IGNORECASE,
)
_SECRET_BARE = re.compile(
    rf"""
    (?P<head>(?<![\w.-])(?P<name>{_NAME})["']?\s*(?:=>|:=|=|:)\s*)
    (?P<value>[A-Za-z0-9_\-+/=.~!@%^*]{{16,}})
    (?=\s*(?:[,;)\]}}\#]|$))
    """,
    re.VERBOSE | re.IGNORECASE,
)
_SECRET_ELEMENT = re.compile(
    rf"(?P<head><(?P<name>{_NAME})>\s*)(?P<value>[^<>\s]{{16,}})(?=\s*</)",
    re.VERBOSE | re.IGNORECASE,
)
_AUTH_HEADER = re.compile(
    r"(?P<head>\b(?P<name>Bearer|Basic|bearer)\s+)(?P<value>[A-Za-z0-9_\-+/=.~]{16,})"
)
# scheme://user:password@host. Any password counts, unless it or the host is plainly a stand-in.
_URL_PASSWORD = re.compile(
    r"(?P<head>\b[a-z][a-z0-9+.-]*://(?P<user>[^\s:/@\"'`]*):)(?P<value>[^\s/@\"'`]{6,})"
    r"(?=@(?P<host>[\w.\[-]+))",
    re.IGNORECASE,
)
_EXAMPLE_HOST = re.compile(r"(?:^|\.)(?:example(?:\.\w+)?|test|invalid|localhost)$|^host$", re.I)
_STAND_INS = frozenset(
    "admin changeme example guest passwd password postgres pwd root secret "
    "mypassword yourpassword your_password your-password my-password my_password".split()
)

# Languages whose values are often written without quotes. In the others, an unquoted value is an
# expression. An unknown language counts as one of these.
_CODE = frozenset(
    "c cpp csharp dart go java javascript kotlin objc ocaml php python ruby rust scala "
    "solidity sql swift typescript notebook".split()
)
_WORD_RE = re.compile(r"v?\d{1,4}[a-z]?|[a-z0-9]{1,3}|[A-Za-z]?[a-z]+|[A-Z]+")
_CAMEL_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")
_HEX_RE = re.compile(r"[0-9a-f-]{16,}|[0-9A-F-]{16,}")

_PRIVATE_KEY_BEGIN = re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----")
_PRIVATE_KEY_END = re.compile(r"-----END (?:[A-Z]+ )*PRIVATE KEY-----")
# A line of a key block: base64, perhaps inside a string, or a header of an encrypted key.
_KEY_MATERIAL = re.compile(
    # `\\\\` opens each line of a Zig multi-line string.
    r"^[\s\"'`+(]*(?:\\\\)?\s*(?:(?:Proc-Type|DEK-Info): .*|[A-Za-z0-9+/=]+)(?:\\[nr])*[\s\"'`+,;)\\]*$"
)
_KEY_START = re.compile(r"[A-Za-z0-9+/]{16,}|(?:Proc-Type|DEK-Info): ")


def _looks_random(value: str) -> bool:
    """Long, mixed-character, high-entropy literals look like keys; words and paths don't."""
    if len(value) < 16 or "/" in value.strip("/") and value.count("/") > 2:
        return False
    if re.search(r"://|\$\{|\{\{|\{[^{}]*\}|<\w+>|%\(", value):
        return False  # an address, or a template that is filled in later
    if _HEX_RE.fullmatch(value):
        # Sixteen kinds of character can't reach the entropy below.
        digits = sum(ch.isdigit() for ch in value)
        return 0 < digits < len(value.replace("-", "")) and len(set(value) - {"-"}) >= 8
    if _is_words(value):
        return False
    classes = sum(any(test(ch) for ch in value) for test in (str.islower, str.isupper, str.isdigit))
    counts = Counter(value)
    entropy = -sum(n / len(value) * math.log2(n / len(value)) for n in counts.values())
    return classes >= 2 and entropy >= 3.5


def _is_words(value: str) -> bool:
    """``payments-db-credentials-v2``, ``openai/gpt-oss-120b``, ``defaultTokenProvider``."""
    parts = [part for part in re.split(r"[^A-Za-z0-9]+", value) if part]
    if all(_WORD_RE.fullmatch(part) for part in parts):
        return True
    pieces = [piece for part in parts for piece in _CAMEL_RE.findall(part)]
    return sum(map(len, pieces)) / max(len(pieces), 1) >= 4


def redact_lines(lines: Iterable[str], language: str | None = None) -> tuple[list[str], int]:
    """Return ``lines`` with secrets masked, plus how many were masked. ``language`` is the
    file's, as the index names it."""
    source = list(lines)
    out: list[str] = []
    masked = 0
    in_private_key = False
    for at, line in enumerate(source):
        if in_private_key:
            if _PRIVATE_KEY_END.search(line):
                in_private_key = False
                out.append(line)
                continue
            if not line.strip() or _KEY_MATERIAL.match(line):
                out.append(MASK)
                continue
            in_private_key = False  # the excerpt continues with something else
        begin = _PRIVATE_KEY_BEGIN.search(line)
        if begin is not None:
            if _PRIVATE_KEY_END.search(line) or _KEY_START.search(line, begin.end()):
                masked += 1
                out.append(MASK)  # the key is on this line (e.g. inside a JSON string)
                in_private_key = _PRIVATE_KEY_END.search(line) is None
                continue
            following = next((later for later in source[at + 1 :] if later.strip()), "")
            if _KEY_MATERIAL.match(following) and _KEY_START.search(following):
                masked += 1
                in_private_key = True
                out.append(line)
                continue
        elif _PRIVATE_KEY_END.search(line) and out and _is_key_line(out[-1]):
            # The excerpt starts inside the block.
            masked += 1
            for back in range(len(out) - 1, -1, -1):
                if not _is_key_line(out[back]):
                    break
                out[back] = MASK
        new, hits = _mask_line(line, language=language)
        masked += hits
        out.append(new)
    return out, masked


def _is_key_line(line: str) -> bool:
    return bool(_KEY_MATERIAL.match(line) and _KEY_START.search(line))


def _mask_line(line: str, *, language: str | None) -> tuple[str, int]:
    new, hits = _KNOWN_FORMATS.subn(MASK, line)

    def value(match: re.Match[str]) -> str:
        nonlocal hits
        if _DESCRIBES.search(match["name"]) or not _looks_random(match["value"]):
            return match.group(0)
        hits += 1
        quote = match.groupdict().get("quote") or ""
        return f"{match['head']}{quote}{MASK}{quote}"

    def bare_value(match: re.Match[str]) -> str:
        # Perl can contain raw data after __DATA__, so exempt only constant names.
        if language == "perl" and re.fullmatch(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+", match["value"]):
            return match.group(0)
        # `settings.OPENAI_API_KEY` is where the key comes from, not the key.
        dotted = re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", match["value"])
        return match.group(0) if dotted else value(match)

    def url_password(match: re.Match[str]) -> str:
        nonlocal hits
        word = match["value"]
        stand_in = word.lower() in _STAND_INS or word.lower() == match["user"].lower()
        stand_in = stand_in or bool(_EXAMPLE_HOST.search(match["host"]))
        if stand_in or re.search(r"[${}<>%*\\\[\]()]|\.\.\.", word) or word.isupper():
            return match.group(0)
        hits += 1
        return f"{match['head']}{MASK}"

    new = _URL_PASSWORD.sub(url_password, new)
    new = _SECRET_LITERAL.sub(value, new)
    new = _SECRET_FALLBACK.sub(value, new)
    new = _ELIXIR_SECRET.sub(value, new)
    new = _SECRET_ELEMENT.sub(value, new)
    new = _AUTH_HEADER.sub(value, new)
    if language not in _CODE:
        new = _SECRET_BARE.sub(bare_value, new)
    return new, hits


def redact_text(text: str) -> str:
    """Mask secrets in ``text`` line by line (line count is preserved)."""
    return "\n".join(redact_lines(text.split("\n"))[0])


def redact_excerpts(excerpts: Iterable[ContextExcerpt]) -> tuple[list[ContextExcerpt], int]:
    """Mask secrets in each excerpt's lines; spans (and so citations) are untouched."""
    result: list[ContextExcerpt] = []
    total = 0
    for excerpt in excerpts:
        lines, masked = redact_lines(excerpt.lines, excerpt.language)
        total += masked
        result.append(dataclasses.replace(excerpt, lines=tuple(lines)) if masked else excerpt)
    return result, total
