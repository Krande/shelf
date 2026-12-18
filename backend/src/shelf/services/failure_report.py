"""Turn an exception into something safe to post on a public tracker.

Two jobs, both pure (no I/O), so they can be tested without a database
or a forge:

* **Fingerprint.** The same root cause must land on the same issue no
  matter which document, user, id or moment it happened with. The hash
  covers the exception type, where it was raised (shelf's own frames,
  without line numbers so an unrelated edit above doesn't split an
  issue), what was being done (route template or job kind) and the
  message with everything variable — ids, numbers, timestamps, UUIDs,
  hex, paths, quoted values — collapsed to a placeholder.

* **Scrub.** The tracker may be public, so what reaches it carries no
  secrets (tokens, credentials, cookies, auth headers, the instance's
  own configured secrets) and no user content (e-mails, file names,
  titles, quoted values, paths). User content is not dropped silently:
  it becomes `<kind:hash>`, and the hash → value pairs go to shelf's
  own log (`log_redactions`) so an admin can find what a report refers
  to. Secrets are replaced outright and never logged.

Exception *messages* are scrubbed aggressively, since that is where
values end up. Stack frames are shelf's code: paths are cut back to the
package so no install location or home directory leaks, and source
lines get the secret pass only.
"""

from __future__ import annotations

import hashlib
import logging
import re
import traceback
from collections.abc import Iterable
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

MESSAGE_CAP = 2_000
STACK_CAP = 30_000
FRAMES_PER_EXCEPTION = 40
CHAIN_LIMIT = 5

REDACTED = "<redacted>"
SECRET_MIN_CHARS = 8


def short_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:8]


# ── Patterns ─────────────────────────────────────────────────────────────────

# scheme://user:password@host
_URL_CREDENTIALS = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s:@]+:[^/\s@]+@")
# Authorization: Bearer xyz / token xyz / Basic xyz
_AUTH_SCHEME = re.compile(r"(?i)\b(bearer|basic|token|digest)\s+[A-Za-z0-9._~+/=-]{6,}")
# password=..., "api_key": "...", Cookie: ..., session=...
_KEY_VALUE = re.compile(
    r"""(?ix)
    \b(
        password|passwd|pwd|secret|client[_-]?secret|token|access[_-]?token
        |refresh[_-]?token|api[_-]?key|access[_-]?key|secret[_-]?key
        |private[_-]?key|authorization|proxy-authorization|cookie|set-cookie
        |session|sessionid|credentials?|x-api-key|signature|x-amz-signature
    )\b
    (["']?\s*[:=]\s*)
    ("[^"\n]*"|'[^'\n]*'|[^\s,;&}\]\)]+)
    """
)
# Token shapes worth catching wherever they appear.
_TOKEN_SHAPES = re.compile(
    r"""(?x)
    \bshelf_[0-9a-f]{16,}
    |\bgh[pousr]_[A-Za-z0-9]{20,}
    |\bgithub_pat_[A-Za-z0-9_]{20,}
    |\bglpat-[A-Za-z0-9_-]{16,}
    |\bAKIA[0-9A-Z]{16}\b
    |\bxox[abpr]-[A-Za-z0-9-]{10,}
    |\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}
    |\b[A-Fa-f0-9]{32,}\b
    |\b[A-Za-z0-9+/_-]{40,}={0,2}
    """
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Postgres: DETAIL:  Key (email)=(someone@example.com) already exists.
_PG_KEY_VALUES = re.compile(r"(Key \([^)]*\)=\()(.*?)(\)\s)", re.DOTALL)
# 'quoted' or "quoted" values on one line.
_QUOTED = re.compile(r"""'([^'\n]{1,500})'|"([^"\n]{1,500})\"""")
# Absolute paths, POSIX or Windows.
_PATH = re.compile(r"""(?<![\w<>:/])(?:[A-Za-z]:\\|/)(?:[^\s/\\'"<>|]+[/\\])+[^\s/\\'"<>|,;)]*""")
# A bare file name with a document-ish extension.
_FILENAME = re.compile(
    r"""(?ix)
    (?<![\w<])[\w.()\[\]-]*\w
    \.(?:pdf|docx?|dotx?|xlsx?|xlsm|pptx?|odt|ods|odp|odg|rtf|txt|md|csv
        |tsv|epub|png|jpe?g|tiff?|gif|webp|bmp|heic|svg|zip|html?|xml|json
        |msg|eml)\b
    """
)
_PYDANTIC_INPUT = re.compile(r"input_value=.*?(?=, input_type=|\]$)", re.MULTILINE)
# A run of this many words found in the document's text is struck.
STRIKE_WORDS = 4
STRIKE_MIN_CHARS = 16
# Exact lines build_report writes between frames; anything else is not
# trusted to be one.
_STACK_HEADERS = frozenset(
    {
        "Traceback (most recent call last):",
        "The above exception was the direct cause of the following exception:",
        "During handling of the above exception, another exception occurred:",
        "…[truncated]",
    }
)
_FRAME_LINE = re.compile(r'^  File "[^"\n]*", line \d+, in [\w<>.]+$')
# Cap on the document text a job's report is checked against. Shingles
# take memory and time in proportion; two million characters is several
# hundred pages, and the start of a document is where a failing job
# usually is.
CORPUS_CAP = 2_000_000


def corpus_shingles(chunks: Iterable[str]) -> set[int]:
    """Hashes of every run of STRIKE_WORDS words in `chunks`, taken as one
    text (runs cross chunk boundaries). Built once per report, so each
    window of a message is a set lookup rather than a scan of the text.
    Python's str hash is enough: a collision only strikes a few extra
    words of a message."""
    out: set[int] = set()
    tail: list[str] = []
    size = 0
    for chunk in chunks:
        if size >= CORPUS_CAP:
            break
        chunk = chunk[: CORPUS_CAP - size]
        size += len(chunk)
        words = tail + chunk.split()
        for i in range(len(words) - STRIKE_WORDS + 1):
            out.add(hash(" ".join(words[i : i + STRIKE_WORDS])))
        tail = words[-(STRIKE_WORDS - 1) :]
    return out


_PLACEHOLDER = re.compile(r"<([a-z]+):[0-9a-f]{8}>")


@dataclass
class Scrubber:
    """Scrubs text and remembers what it hashed away.

    `secrets` are literal values that must never appear (the configured
    token, database password, ...): replaced with `<redacted>`, not
    hashed, not logged. `sensitive` are literal user values the caller
    knows about (the file name and title of the document a job was
    working on): hashed like any other user content.
    """

    secrets: Iterable[str] = ()
    sensitive: Iterable[str] = ()
    # The text of the document a job was working on, if known, as one
    # string or as chunks (pages): runs of words from it are struck
    # wherever they turn up (`strike_text`).
    corpus: str | Iterable[str] = ""
    redactions: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Longest first so a secret containing another is removed whole.
        # Short values are skipped: struck literally, a password like the
        # dev stack's "shelf" would blank out every path in the trace.
        self._secrets = sorted(
            {s for s in self.secrets if s and len(s) >= SECRET_MIN_CHARS},
            key=len,
            reverse=True,
        )
        self._sensitive = sorted(
            {s for s in self.sensitive if s and len(s.strip()) >= 3},
            key=len,
            reverse=True,
        )

        chunks = [self.corpus] if isinstance(self.corpus, str) else self.corpus
        self._shingles = corpus_shingles(chunks)

    def _mark(self, kind: str, value: str) -> str:
        h = short_hash(value)
        self.redactions[h] = value
        return f"<{kind}:{h}>"

    # The pass that every piece of text gets, code included.
    def secrets_only(self, text: str) -> str:
        for s in self._secrets:
            text = text.replace(s, REDACTED)
        text = _URL_CREDENTIALS.sub(lambda m: f"{m.group(1)}{REDACTED}@", text)
        text = _AUTH_SCHEME.sub(lambda m: f"{m.group(1)} {REDACTED}", text)
        text = _KEY_VALUE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
        text = _TOKEN_SHAPES.sub(REDACTED, text)
        return text

    def strike_text(self, text: str) -> str:
        """Replace every run of STRIKE_WORDS or more words that also occurs
        in the document's text. Whitespace is compared collapsed, since
        extracted text and an error message rarely break lines alike.
        Each window is one set lookup against the corpus's shingles."""
        if not self._shingles:
            return text
        words = list(re.finditer(r"\S+", text))
        spans: list[tuple[int, int]] = []
        for i in range(len(words) - STRIKE_WORDS + 1):
            run = " ".join(w.group(0) for w in words[i : i + STRIKE_WORDS])
            if len(run) >= STRIKE_MIN_CHARS and hash(run) in self._shingles:
                a, b = words[i].start(), words[i + STRIKE_WORDS - 1].end()
                if spans and a <= spans[-1][1]:
                    spans[-1] = (spans[-1][0], b)
                else:
                    spans.append((a, b))
        for a, b in reversed(spans):
            text = text[:a] + self._mark("text", text[a:b]) + text[b:]
        return text

    def _values(self, text: str) -> str:
        # SQLAlchemy appends the bound values verbatim; they are whatever
        # the user sent.
        cut = text.find("[parameters:")
        if cut != -1:
            tail = text.find("(Background on this error", cut)
            text = (
                text[:cut]
                + f"[parameters: {REDACTED}]"
                + ("\n" + text[tail:] if tail != -1 else "")
            )
        # pydantic: `[type=..., input_value={'title': ...}, input_type=dict]`
        text = _PYDANTIC_INPUT.sub(f"input_value={REDACTED}", text)
        return _PG_KEY_VALUES.sub(lambda m: f"{m.group(1)}{REDACTED}{m.group(3)}", text)

    def _literals(self, text: str) -> str:
        for s in self._sensitive:
            if s in text:
                text = text.replace(s, self._mark("user", s))
        return text

    def stack(self, text: str) -> str:
        """For a trace rendered elsewhere (a worker's). Only what is
        certainly code is treated as code — a `  File "…", line N, in f`
        line and the source line right after it — and gets the secret
        pass. Every other line is part of an exception message, indented
        or not (subprocess stderr, pydantic's error list), and gets the
        full `message` pass."""
        out = []
        after_frame = False
        for line in text.split("\n"):
            if _FRAME_LINE.match(line):
                out.append(self.secrets_only(line))
                after_frame = True
                continue
            if after_frame and line.startswith("    "):
                out.append(self.secrets_only(line))
            elif not line.strip() or line in _STACK_HEADERS:
                out.append(line)
            else:
                out.append(self.message(line))
            after_frame = False
        return "\n".join(out)

    def message(self, text: str) -> str:
        """Everything: secrets, then user content."""
        text = self.secrets_only(text)
        text = self._values(text)
        # Known values first, whole, before patterns break them up.
        text = self._literals(text)
        text = self.strike_text(text)
        # SQLAlchemy appends the bound values verbatim; they are whatever
        # the user sent.
        # Quoted values before the finer passes, so a quoted path or name
        # becomes one placeholder standing for the whole value.
        text = _QUOTED.sub(self._quoted, text)
        text = self._literals(text)
        text = _EMAIL.sub(lambda m: self._mark("email", m.group(0)), text)
        text = _PATH.sub(lambda m: self._mark("path", m.group(0)), text)
        text = _FILENAME.sub(lambda m: self._mark("file", m.group(0)), text)
        return text

    def _quoted(self, m: re.Match[str]) -> str:
        inner = m.group(1) or m.group(2)
        # Already a placeholder (a quoted e-mail, a quoted path): leave it
        # rather than hashing the placeholder a second time.
        if _PLACEHOLDER.fullmatch(inner) or inner == REDACTED:
            return m.group(0)
        return self._mark("str", inner)

    def log_redactions(self, fingerprint: str) -> None:
        """Write hash → value to shelf's own log, so an admin reading the
        public issue can find what `<file:1a2b3c4d>` stood for."""
        for h, value in self.redactions.items():
            log.info("failure report %s: <%s> stands for %r", fingerprint, h, value)


# ── Fingerprint ──────────────────────────────────────────────────────────────

_FP_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"
)
_FP_UUID = re.compile(
    r"\b[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}\b"
)
_FP_HEX = re.compile(r"\b0x[0-9a-fA-F]+\b|\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{6,}\b")
_FP_NUMBER = re.compile(r"\d+(?:\.\d+)?")


def normalize_message(text: str) -> str:
    """Collapse everything that varies between occurrences of one cause.

    Runs on an already scrubbed message, so the `<kind:hash>`
    placeholders lose their hash here too.
    """
    text = _PLACEHOLDER.sub(lambda m: f"<{m.group(1)}>", text)
    text = text.replace(REDACTED, "<redacted>")
    text = _FP_TIMESTAMP.sub("<ts>", text)
    text = _FP_UUID.sub("<uuid>", text)
    text = _PATH.sub("<path>", text)
    text = _FP_HEX.sub("<hex>", text)
    text = _FP_NUMBER.sub("<n>", text)
    return " ".join(text.split())[:300]


def relative_path(filename: str) -> str:
    """Cut a source path back to something install-independent.

    shelf's own files become `shelf/...`; libraries what follows
    `site-packages/`; anything else its last three components. Keeps
    home directories and install locations out of the report.
    """
    path = filename.replace("\\", "/")
    for marker in ("/site-packages/", "/dist-packages/"):
        if marker in path:
            return path.rsplit(marker, 1)[1]
    if "/shelf/" in path:
        return "shelf/" + path.rsplit("/shelf/", 1)[1]
    return "/".join(path.split("/")[-3:])


def _chain(exc: BaseException) -> list[BaseException]:
    """Oldest cause first, the exception that escaped last."""
    out: list[BaseException] = []
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen and len(out) < CHAIN_LIMIT:
        seen.add(id(cur))
        out.append(cur)
        cur = cur.__cause__ or (None if cur.__suppress_context__ else cur.__context__)
    out.reverse()
    return out


def type_name(exc: BaseException) -> str:
    t = type(exc)
    mod = t.__module__
    return t.__qualname__ if mod in ("builtins", "__main__") else f"{mod}.{t.__qualname__}"


def _raw_message(exc: BaseException) -> str:
    try:
        text = str(exc)
    except Exception:  # a broken __str__ must not break reporting
        text = "<unprintable>"
    notes = getattr(exc, "__notes__", None)
    if isinstance(notes, list):
        text += "".join(f"\n{n}" for n in notes if isinstance(n, str))
    return text


@dataclass(frozen=True)
class FailureReport:
    fingerprint: str
    kind: str
    context: str
    error_type: str
    message: str
    stack: str


def build_report(
    exc: BaseException,
    *,
    kind: str,
    context: str,
    secrets: Iterable[str] = (),
    sensitive: Iterable[str] = (),
    defer: bool = False,
) -> tuple[FailureReport, Scrubber]:
    """Fingerprint and scrub one failure. Pure; never raises on odd input.

    `defer=True` is for workers, whose report is scrubbed again where the
    job's document is known (`rescrub`): messages then get only the
    secret pass here, so the receiving side still sees a file name or a
    title whole and can strike it — a pattern pass here would have cut
    it into pieces it can no longer recognise. The fingerprint is always
    taken from a fully scrubbed message.
    """
    scrub = Scrubber(secrets=secrets, sensitive=sensitive)

    def outgoing(text: str) -> str:
        return scrub._values(scrub.secrets_only(text)) if defer else scrub.message(text)

    chain = _chain(exc)

    stack_parts: list[str] = []
    own_frames: list[str] = []
    any_frames: list[str] = []
    for i, link in enumerate(chain):
        if i:
            stack_parts.append(
                "\nThe above exception was the direct cause of the following exception:\n"
                if link.__cause__ is chain[i - 1]
                else "\nDuring handling of the above exception, another exception occurred:\n"
            )
        frames = traceback.extract_tb(link.__traceback__)[-FRAMES_PER_EXCEPTION:]
        stack_parts.append("Traceback (most recent call last):")
        for f in frames:
            rel = relative_path(f.filename)
            stack_parts.append(f'  File "{rel}", line {f.lineno}, in {f.name}')
            if f.line:
                stack_parts.append("    " + scrub.secrets_only(f.line.strip()))
            if link is exc:
                where = f"{rel}:{f.name}"
                any_frames.append(where)
                if rel.startswith("shelf/"):
                    own_frames.append(where)
        msg = outgoing(_raw_message(link))
        stack_parts.append(f"{type_name(link)}: {msg}" if msg else type_name(link))

    raw = _raw_message(exc)
    message = outgoing(raw)
    fp_message = scrub.message(raw) if defer else message
    if len(message) > MESSAGE_CAP:
        message = message[:MESSAGE_CAP] + " …[truncated]"
    stack = "\n".join(stack_parts)
    if len(stack) > STACK_CAP:
        # The end holds the frames nearest the error; keep those.
        stack = "…[truncated]\n" + stack[-STACK_CAP:]

    root = chain[0]
    basis = "\n".join(
        [
            kind,
            context,
            type_name(exc),
            type_name(root) if root is not exc else "",
            *(own_frames or any_frames[-3:]),
            normalize_message(fp_message[:MESSAGE_CAP]),
        ]
    )
    fp = hashlib.sha256(basis.encode()).hexdigest()[:12]
    return (
        FailureReport(
            fingerprint=fp,
            kind=kind,
            context=context,
            error_type=type_name(exc),
            message=message,
            stack=stack,
        ),
        scrub,
    )


def rescrub(
    report: FailureReport,
    *,
    secrets: Iterable[str] = (),
    sensitive: Iterable[str] = (),
    corpus: str | Iterable[str] = "",
) -> tuple[FailureReport, Scrubber]:
    """Scrub a report again where more is known than where it was built:
    the server's secrets, the job's document and its text. Idempotent on
    what is already scrubbed; the fingerprint is kept."""
    scrub = Scrubber(secrets=secrets, sensitive=sensitive, corpus=corpus)
    message = scrub.message(report.message)
    if len(message) > MESSAGE_CAP:
        message = message[:MESSAGE_CAP] + " …[truncated]"
    stack = scrub.stack(report.stack)
    if len(stack) > STACK_CAP:
        stack = "…[truncated]\n" + stack[-STACK_CAP:]
    return (
        FailureReport(
            fingerprint=report.fingerprint,
            kind=report.kind,
            context=report.context,
            error_type=report.error_type[:200],
            message=message,
            stack=stack,
        ),
        scrub,
    )


# ── Rendering ────────────────────────────────────────────────────────────────

BODY_CAP = 60_000  # GitHub refuses bodies over 65 536 characters


def _fence(text: str) -> str:
    # A fence longer than any backtick run inside, so content can't close
    # the block early and turn into live markdown (mentions, links).
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}text\n{text}\n{fence}"


def issue_label(fingerprint: str) -> str:
    return f"failure-fp:{fingerprint}"


def issue_title(kind: str, context: str, error_type: str) -> str:
    what = "request" if kind == "request" else "job"
    short = error_type.rsplit(".", 1)[-1]
    return f"[shelf] {short} in {what} {context}"[:200]


def issue_body(
    *,
    fingerprint: str,
    kind: str,
    context: str,
    error_type: str,
    message: str,
    stack: str,
    version: str,
    first_seen: str,
    last_seen: str,
    count: int,
    failed_attempts: int | None = None,
) -> str:
    what = "Request" if kind == "request" else "Background job"
    head = "\n".join(
        [
            "Reported automatically by shelf.",
            "",
            f"- **{what}:** `{context}`",
            f"- **Error:** `{error_type}`",
            f"- **Version:** `{version}`",
            f"- **First seen:** {first_seen}",
            f"- **Last seen:** {last_seen}",
            f"- **Occurrences:** {count}"
            + (
                f" (failed attempts, retries included: {failed_attempts})"
                if kind == "job" and failed_attempts
                else ""
            ),
            f"- **Fingerprint:** `{fingerprint}`",
            "",
            "### Message",
            _fence(message or "(none)"),
            "",
            "### Stack trace",
        ]
    )
    foot = (
        "\n\nValues shown as `<kind:hash>` were removed before posting; "
        "shelf's log has the hash next to the original. Further "
        "occurrences are added as comments."
    )
    room = BODY_CAP - len(head) - len(foot) - 64
    if len(stack) > room:
        stack = "…[truncated]\n" + stack[-max(room, 0) :]
    return head + "\n" + _fence(stack) + foot


def comment_body(
    *,
    new: int,
    count: int,
    last_seen: str,
    version: str,
    message: str,
    failed_attempts: int | None = None,
) -> str:
    attempts = f"; {failed_attempts} failed attempts in all" if failed_attempts else ""
    return "\n".join(
        [
            f"Seen **{new}** more time{'s' if new != 1 else ''} "
            f"(**{count}** in all{attempts}), most recently {last_seen} on `{version}`.",
            "",
            "Latest message:",
            _fence(message or "(none)"),
        ]
    )[:BODY_CAP]
