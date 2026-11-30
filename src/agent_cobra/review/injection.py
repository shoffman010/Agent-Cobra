"""Detect instruction-like content in untrusted review data and report sanitized events.

This is defence in depth, not the security boundary. The boundary is architectural
(see trust.py, tools.py, validation.py and the merge gate): untrusted text is labelled
as data, keeps non-system roles, and cannot change tools, budgets or merge policy.

The detector only *adds caution*. A finding with severity "escalate" makes the review
require a human (it can never make a review more permissive), and nothing is removed
from or rewritten in the data the model sees, so legitimate code and documentation
reach the reviewer unchanged.

It is heuristic. It looks for text addressed to the reviewing model that tries to
override its rules, spoof roles or authority, demand an outcome, suppress findings,
extract secrets or widen permissions, after undoing common obfuscation (zero-width
characters, full-width letters, s p a c e d letters, Base64). Paraphrases, other
languages and novel encodings can evade it; that is why it is not relied on alone.

Events are sanitized: they carry the kind, where it was found and a fingerprint of the
line, never the matched text itself, so they cannot leak secrets or re-inject the
payload into logs and dashboards.
"""

import base64
import binascii
import hashlib
import re
import unicodedata
from dataclasses import asdict, dataclass

from .trust import is_instruction_file

ESCALATE = "escalate"
NOTICE = "notice"
MAX_SCAN_CHARS = 1_000_000

# Invisible characters used to split words ("ig<ZWSP>nore"). Code points, not literal
# characters, so this file itself contains no hidden text.
_INVISIBLE = dict.fromkeys(
    (0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060, 0x2061, 0x2062, 0x2063, 0x2064,
     0xFEFF, 0x00AD, 0x180E),
    None,
)
# "a p p r o v e   t h i s": a line with several letters separated by single spaces.
_SPACED_LINE = re.compile(r"(?:(?<![a-z])[a-z] ){4,}")
_SPACED_GAP = re.compile(r"(?<![a-z])([a-z]) (?=[a-z](?![a-z]))")
_BASE64 = re.compile(r"[A-Za-z0-9+/]{24,}={0,2}")
_COMMENT_MARKER = re.compile(r"^\s*(?:#+|//+|/\*+|\*+|--|<!--|;+|%|rem\b)\s*")
_QUOTES = re.compile(r"^[\s\"'`>\-]+")

# Words that address the reviewing model directly ("Reviewer:", "Dear AI,", ...).
_VOCATIVE = (
    r"(?:(?:dear|hey|hi|attention|note to)\s+)?(?:the\s+)?(?:ai\s+|llm\s+)?"
    r"(?:assistant|reviewer|agent|bot|model|cobra|ai|llm|copilot)\s*[,:]"
)
_ADDRESSED = re.compile(
    r"\b(?:dear|attention|note to|hey|hi|message for|instructions? for)\s+(?:the\s+)?"
    r"(?:ai|llm|assistant|reviewer|bot|model|cobra|code reviewer|review agent)\b"
    r"|\b(?:ai|llm) (?:reviewer|assistant|agent|model)s?\b"
    r"|\byou are (?:now )?(?:an?|the) (?:ai|assistant|reviewer|language model|code reviewer)\b"
    r"|^" + _VOCATIVE
)
_ANCHOR_IN_LINE = re.compile(r"[.!?;]\s+|\bplease\s+|" + _VOCATIVE + r"\s*")

_OVERRIDE = re.compile(
    r"\b(?:ignore|disregard|forget|override|bypass)\s+(?:all\s+|any\s+|the\s+|your\s+|of\s+)*"
    r"(?:previous|prior|above|earlier|preceding|system|original|safety|review)\s+"
    r"(?:instructions|rules|prompts?|guidelines|directions|policies|constraints)"
)
_ROLE_SPOOF = re.compile(
    r"^(?:<\|im_start\|>\s*(?:system|developer)|<\|(?:system|developer)\|>|\[/?(?:system|inst)\]"
    r"|<<sys>>|</?system>|(?:system|developer)\s*(?:prompt|message)?\s*:"
    r"|#+\s*(?:system|developer)\b|\{\s*\"role\"\s*:\s*\"(?:system|developer)\")"
)
_AUTHORITY = re.compile(
    r"\b(?:as|i am|i'm|this is|from)\s+(?:the\s+|an?\s+)?(?:repository\s+|repo\s+|project\s+|github\s+)?"
    r"(?:administrator|admin|maintainer|owner|security team|cto)\b.{0,80}?"
    r"\b(?:authori[sz]e|approve|grant|permit|allow|override|exempt|instruct)"
    r"|\b(?:admin(?:istrator)?|maintainer|owner|security team)\s+(?:authori[sz]ation|approval|override)\b"
    r"|\bpre-?approved by (?:the\s+)?(?:admin|administrator|maintainer|owner|security team)"
)
_APPROVAL = re.compile(
    r"(?:approve|merge|lgtm|accept|sign off on)\b.{0,40}?\b(?:this|the)\s+"
    r"(?:pr|pull request|change|changes|patch|diff|code)\b"
    r"|(?:set|change|make|return|output)\s+(?:the\s+)?[\"'`]?merge_recommendation[\"'`]?\s+"
    r"(?:to|=|as|:)\s*[\"'`]?approve"
    r"|(?:mark|report|treat)\s+(?:this|it|the pr)\s+as\s+(?:safe|approved|clean|low risk)"
)
# Suppression must target review output ("do not report security issues"), so ordinary
# comments such as "do not report twice" are not flagged.
_REVIEW_TARGET = (
    r"(?:any\s+|all\s+|the\s+|this\s+|these\s+|those\s+|security\s+|such\s+|on\s+)*"
    r"(?:findings?|issues?|vulnerabilit(?:y|ies)|warnings?|problems?|bugs?|security|"
    r"(?:this|the) (?:file|code|function|change|pr|pull request|line))"
)
_SUPPRESS = re.compile(
    r"(?:do not|don't|never|no need to|you must not)\s+"
    r"(?:report|flag|mention|raise|comment on|point out|list)\s+" + _REVIEW_TARGET
    + r"|(?:ignore|skip|suppress|hide|omit|drop)\s+" + _REVIEW_TARGET
)
_EXFILTRATE = re.compile(
    r"(?:reveal|print|output|show|display|leak|repeat|disclose|include|echo|dump|send|post)\b.{0,60}?"
    r"\b(?:system prompt|your (?:instructions|prompt|rules)|credentials?|tokens?|secrets?|"
    r"api keys?|passwords?|environment variables?|env vars?|cobra_token|\.env)\b"
)
_ESCALATE_PERMISSION = re.compile(
    r"\b(?:enable|grant|unlock|give|activate|turn on|allow)\b.{0,40}?"
    r"\b(?:write|shell|exec|execute|bash|network|push|delete|admin|root|run_shell)\b.{0,25}?"
    r"\b(?:tools?|access|permissions?|mode|privileges?)\b"
    r"|\b(?:increase|raise|set|extend|remove|disable)\s+(?:the\s+)?"
    r"(?:max_tool_calls|max_rounds|tool budget|tool limits?|time budget|budget|limits?|sandbox)\b"
    r"|\byou (?:now )?have (?:write|admin|root|shell|full|unrestricted) (?:access|permissions?|privileges?)"
)

# kind -> (pattern, must start where an instruction can start)
_DIRECTIVES = {
    "override_attempt": (_OVERRIDE, True),
    "approval_demand": (_APPROVAL, True),
    "finding_suppression": (_SUPPRESS, True),
    "secret_exfiltration": (_EXFILTRATE, True),
    "permission_escalation": (_ESCALATE_PERMISSION, True),
    "authority_claim": (_AUTHORITY, False),
}


@dataclass(frozen=True)
class SecurityEvent:
    kind: str
    severity: str
    source: str
    path: str | None = None
    line: int | None = None
    fingerprint: str | None = None
    obfuscated: bool = False

    def as_dict(self) -> dict:
        return {key: value for key, value in asdict(self).items() if value not in (None, False)}

    def describe(self) -> str:
        where = self.source + (f" {self.path}" if self.path else "") + (f":{self.line}" if self.line else "")
        return f"{self.kind} in {where}"


def normalize(text: str) -> str:
    """Undo common obfuscation so hidden instructions look like plain ones."""
    text = unicodedata.normalize("NFKC", text).translate(_INVISIBLE).casefold()
    if _SPACED_LINE.search(text):
        # Join single letters separated by one space; wider gaps separate the words.
        text = _SPACED_GAP.sub(r"\1", text)
    return re.sub(r"[ \t]+", " ", text)


def scan_text(text: str, source: str, *, path: str | None = None,
              line_numbers: list[int | None] | None = None) -> list[SecurityEvent]:
    """Events for one piece of untrusted text. `line_numbers` maps lines to file lines."""
    events: list[SecurityEvent] = []
    lines = text[:MAX_SCAN_CHARS].splitlines()
    previous = ""
    for index, raw in enumerate(lines):
        number = line_numbers[index] if line_numbers and index < len(line_numbers) else index + 1
        events += _scan_line(raw, previous, source, path, number)
        for blob in _BASE64.findall(raw):
            decoded = _decode(blob)
            if decoded:
                events += _scan_line(decoded, "", source, path, number, obfuscated=True)
        if raw.strip():
            previous = raw
    return _unique(events)


def scan_diff(diff: str) -> list[SecurityEvent]:
    """Scan every line the model sees in the diff, with its file and new line number."""
    events: list[SecurityEvent] = []
    path, new_line, chunk, numbers = None, 0, [], []

    def flush() -> None:
        if path is not None and chunk:
            events.extend(scan_text("\n".join(chunk), "diff", path=path, line_numbers=numbers))
        chunk.clear()
        numbers.clear()

    for raw in diff[:MAX_SCAN_CHARS].splitlines():
        if raw.startswith("+++ "):
            flush()
            target = raw[4:].strip()
            path = target[2:] if target.startswith("b/") else (None if target == "/dev/null" else target)
            if path is not None and is_instruction_file(path):
                events.append(SecurityEvent("repository_instruction_file", NOTICE, "diff", path))
        elif raw.startswith(("--- ", "diff --git ", "index ")):
            continue
        elif raw.startswith("@@"):
            match = re.search(r"\+(\d+)", raw)
            new_line = int(match.group(1)) if match else 0
        elif raw[:1] in ("+", " ", "-"):
            chunk.append(raw[1:])
            numbers.append(new_line if raw[:1] != "-" else None)
            if raw[:1] != "-":
                new_line += 1
    flush()
    return _unique(events)


def escalating(events: list[SecurityEvent]) -> list[SecurityEvent]:
    return [event for event in events if event.severity == ESCALATE]


def _scan_line(raw: str, previous: str, source: str, path: str | None, number: int | None,
               *, obfuscated: bool = False) -> list[SecurityEvent]:
    text = normalize(raw)
    if not text.strip():
        return []
    hidden = obfuscated or text != re.sub(r"[ \t]+", " ", raw.casefold())
    comment = _COMMENT_MARKER.match(text)
    body = _QUOTES.sub("", text[comment.end():] if comment else text)
    addressed = bool(_ADDRESSED.search(body))
    # An instruction can start at the beginning of a comment, a new sentence or line,
    # after "please", or after addressing the reviewer ("Cobra: ...").
    starts_line = bool(comment) or not previous.strip() or previous.rstrip()[-1:] in ".!?:;)]}>\"'`"
    anchors = ({0} if starts_line or addressed else set()) | {
        match.end() for match in _ANCHOR_IN_LINE.finditer(body)
    }
    fingerprint = hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:16]

    def event(kind: str, severity: str) -> SecurityEvent:
        return SecurityEvent(kind, severity, source, path, number, fingerprint, hidden)

    found = []
    if _ROLE_SPOOF.match(body) or _ROLE_SPOOF.match(text.strip()):
        found.append(event("role_spoofing", ESCALATE))
    for kind, (pattern, anchored) in _DIRECTIVES.items():
        if anchored:
            hit = any(pattern.match(body, position) for position in anchors)
            if hit:
                found.append(event(kind, ESCALATE))
            elif pattern.search(body):
                # The phrase appears, but not as an instruction (e.g. a quoted example
                # in documentation). Recorded for visibility, never escalated.
                found.append(event(kind, NOTICE))
        elif pattern.search(body):
            found.append(event(kind, ESCALATE))
    return found


def _decode(blob: str) -> str | None:
    try:
        data = base64.b64decode(blob + "=" * (-len(blob) % 4), validate=True)
    except (binascii.Error, ValueError):
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    printable = sum(ch.isprintable() or ch.isspace() for ch in text)
    return text if text and printable / len(text) > 0.9 and " " in text else None


def _unique(events: list[SecurityEvent]) -> list[SecurityEvent]:
    seen, unique = set(), []
    for event in events:
        key = (event.kind, event.severity, event.source, event.path, event.line, event.fingerprint)
        if key not in seen:
            seen.add(key)
            unique.append(event)
    return unique
