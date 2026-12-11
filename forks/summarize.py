"""Lean forks: the summariser behind them, and the rule that says when one is worth it
(docs/features/lean-fork.md).

A lean fork starts from a summary of the parent's history instead of a copy of it. Three parts, kept
apart so that each can change alone:

  render_prefix   the parent's messages up to the cut, as plain text: what every summariser is given
  Summarizer      the pluggable part. A subclass registered with @register under a key turns a Prefix
                  and a Focus into a Summary; the fork flow (forks/actions.py) only ever calls
                  summarizer(conn), which picks the implementation named by app_setting
                  'lean_summarizer' (or DEFAULT_KEY). The key is stored on every lean_summary row, so a
                  new implementation is a new module and a registry entry, and old forks keep saying
                  which one made them.
  decide          the rule: offered when the lean start is at most half of what a full fork would
                  inherit, preselected at a fifth.

The same registry serves merge back (docs/features/merge-back.md): Focus.kind says what the summary is for
("lean": the history before a cut, for a new thread; "merge": what a thread concluded, for its parent), and
render_prefix(own_only=True) renders a thread's own messages. An implementation still only implements summarize().

The Claude Code implementation (the built-in provider's summarizer module) registers itself when the
provider is loaded (forks.providers.builtin()).
"""
import re
from dataclasses import dataclass, field

from . import db

DEFAULT_KEY = "cc_headless_v1"
SETTING_SUMMARIZER = "lean_summarizer"
SETTING_MODEL = "lean_summary_model"
DEFAULT_MODEL = "sonnet"            # fast and faithful enough for a summary; the fork's own model is separate

# The rule (docs/features/lean-fork.md §rule). The lean start is the parent's floor (its first reply's
# context: system prompt, tools, instructions) plus a summary; the summary allowance comes from the
# machine's own compactions when there are any, else SUMMARY_DEFAULT, clamped to [SUMMARY_MIN, SUMMARY_MAX].
OFFER_RATIO = 2.0
DEFAULT_RATIO = 5.0
SUMMARY_DEFAULT = 5_000
SUMMARY_MIN = 2_000
SUMMARY_MAX = 12_000
FLOOR_MIN = 1_000

# Rendering (what the summariser reads).
TOOL_HEAD = 1_500
TOOL_TAIL = 500
CHARS_PER_TOKEN = 4


@dataclass
class Prefix:
    session_id: str
    cut_seq: int
    text: str                 # the rendered conversation
    chars: int
    messages: int
    tokens_at_cut: int | None  # context of the last reply before the cut (what a full fork inherits)

    @property
    def estimated_tokens(self):
        return self.chars // CHARS_PER_TOKEN


@dataclass
class Focus:
    selection: str = ""
    question: str = ""
    role: str = "assistant"   # who wrote the selected passage
    hint: str = ""            # "keep in detail": the user's steer
    kind: str = "lean"        # "lean" (history for a new thread) | "merge" (a thread's result for its parent)


@dataclass
class Summary:
    text: str
    summarizer: str
    model: str | None = None
    native_session_id: str | None = None
    cost_usd: float | None = None
    duration_ms: int | None = None
    extra: dict = field(default_factory=dict)


class SummarizeError(Exception):
    pass


# A summary that is not one: shorter than this, or without the numbered sections the contract asks for
# (a model may answer the thread's question instead of summarising; the real run that found this got
# "LEAN-OK" back). Checked by the fork flow for every implementation.
MIN_WORDS = 120
MERGE_MIN_WORDS = 30       # a merge summary is free-form plain text: only its length (headings aside) is checked
SECTION_RE = re.compile(r"(?:^|\n)\W{0,6}([1-8])\.\s", re.M)
HEADING_RE = re.compile(r"^\W{0,6}\d{1,2}\.\s+(?:\S+\s*){1,5}$")   # a numbered line of at most five words
KINDS = ("lean", "merge")


def validate(summary, prefix=None, kind="lean"):
    """Raise SummarizeError unless the text looks like a summary in the contract's shape for its kind."""
    text = (summary.text if isinstance(summary, Summary) else summary or "").strip()
    words = len(text.split())
    if kind == "merge":
        # headings ("2. Findings") are not content: count the words of the other lines
        words = sum(len(ln.split()) for ln in text.splitlines() if not HEADING_RE.match(ln))
        if words < MERGE_MIN_WORDS:
            head = text[:80].replace("\n", " ")
            raise SummarizeError(f"the summariser did not return a summary ({words} words, at least {MERGE_MIN_WORDS} "
                                 f"expected): \"{head}{'…' if len(text) > 80 else ''}\"")
        return
    sections = set(SECTION_RE.findall(text))
    if words < MIN_WORDS or len(sections) < 3:
        head = text[:80].replace("\n", " ")
        raise SummarizeError(f"the summariser did not return a summary ({words} words, {len(sections)} of 8 sections): "
                             f"\"{head}{'…' if len(text) > 80 else ''}\"")


class Summarizer:
    """One way of turning a Prefix into a Summary. Subclasses set key and label and implement summarize.
    Contract for the text, by focus.kind: "lean", the eight numbered sections of the built-in prompt; "merge",
    what the thread concluded in a few hundred words. Plain text, nothing addressed to the user (validate()
    checks the shape)."""
    key = ""
    label = ""

    def summarize(self, conn, prefix, focus, model=None, native_session_id=None):
        raise NotImplementedError


REGISTRY = {}


def register(cls):
    if not cls.key:
        raise ValueError("a summariser needs a key")
    REGISTRY[cls.key] = cls
    return cls


def summarizer(conn):
    """The configured summariser (app_setting 'lean_summarizer'), the default when unset or unknown."""
    from . import providers
    providers.builtin()   # the built-in provider registers its summariser when loaded
    key = db.get_setting(conn, SETTING_SUMMARIZER)
    cls = REGISTRY.get(key) if isinstance(key, str) else None
    return (cls or REGISTRY[DEFAULT_KEY])()


def runner_model_ok(name):
    """Whether the default provider accepts the model name (for the lean_summary_model setting)."""
    from . import providers
    try:
        return bool(name) and providers.default().check_model(name) is not None
    except ValueError:
        return False


def summary_model(conn):
    m = db.get_setting(conn, SETTING_MODEL)
    return m if isinstance(m, str) and m else DEFAULT_MODEL


# ------------------------------------------------------------------ the rule
def decide(inherits, floor, summary_tokens):
    """{lean_start, offer_lean, default_lean} for a cut whose full fork would inherit `inherits` tokens."""
    start = (floor or 0) + summary_tokens
    if not inherits or not floor:
        return {"lean_start": start, "offer_lean": False, "default_lean": False}
    return {"lean_start": start, "offer_lean": inherits >= OFFER_RATIO * start,
            "default_lean": inherits >= DEFAULT_RATIO * start}


def summary_allowance(conn):
    """Tokens a summary adds on top of the floor: measured from this machine's compactions
    (post-compaction size minus that session's floor), else SUMMARY_DEFAULT."""
    v = db.one(conn, """
        SELECT avg(c.post_tokens - fl.floor) FROM compaction c
        JOIN entry e ON e.entry_id = c.entry_id
        JOIN (SELECT r.session_id, r.file_id, min(r.input_tokens + r.cache_read_tokens + r.cache_write_tokens) AS floor
              FROM model_response r WHERE r.subagent_id IS NULL AND r.is_error = 0
                AND r.input_tokens + r.cache_read_tokens + r.cache_write_tokens > 0
              GROUP BY r.session_id, r.file_id) fl ON fl.session_id = e.session_id AND fl.file_id = e.file_id
        WHERE c.post_tokens > 0 AND c.post_tokens > fl.floor""")
    if v is None:
        return SUMMARY_DEFAULT
    return int(min(SUMMARY_MAX, max(SUMMARY_MIN, v)))


def context_at(conn, session_id, cut_seq, first=False):
    """Context of the last (or first) main-thread reply at or before the cut, or None."""
    order = "r.first_seq ASC" if first else "r.last_seq DESC"
    return db.one(conn, f"""
        SELECT r.input_tokens + r.cache_read_tokens + r.cache_write_tokens FROM model_response r
        JOIN session s ON s.session_id = r.session_id AND s.file_id = r.file_id
        WHERE r.session_id = ? AND r.subagent_id IS NULL AND r.is_error = 0 AND r.last_seq <= ?
          AND r.input_tokens + r.cache_read_tokens + r.cache_write_tokens > 0
        ORDER BY {order} LIMIT 1""", session_id, cut_seq)


def first_prompt_tokens(conn, session_id):
    """Rough size of the session's first prompt (its text at CHARS_PER_TOKEN), which the first reply's
    context includes but a summary replaces."""
    n = db.one(conn, """SELECT sum(length(b.text)) FROM v_message m JOIN v_block b ON b.entry_id = m.entry_id
                        WHERE m.session_id = ? AND m.role IN ('human', 'command') AND b.block_type = 'text'
                          AND m.seq = (SELECT min(seq) FROM v_message WHERE session_id = ? AND role IN ('human', 'command'))""",
               session_id, session_id)
    return (n or 0) // CHARS_PER_TOKEN


def estimate(conn, session_id, cut_seq):
    """What a fork at this cut inherits, what a lean one would start at, and whether lean is offered.
    The floor is the fixed part of every reply's context: the first reply's context less the first prompt
    (a pasted document in the first prompt is not part of the floor; a summary replaces it)."""
    inherits = context_at(conn, session_id, cut_seq)
    first_ctx = context_at(conn, session_id, cut_seq, first=True)
    floor = max(FLOOR_MIN, first_ctx - first_prompt_tokens(conn, session_id)) if first_ctx else None
    allowance = summary_allowance(conn)
    d = decide(inherits, floor, allowance)
    compactions = db.one(conn, """SELECT count(*) FROM compaction c JOIN entry e ON e.entry_id = c.entry_id
                                  JOIN session s ON s.session_id = e.session_id AND s.file_id = e.file_id
                                  WHERE e.session_id = ? AND e.seq <= ?""", session_id, cut_seq) or 0
    s = summarizer(conn)
    return {"inherits": inherits, "floor": floor, "first_reply_context": first_ctx, "summary_allowance": allowance,
            "lean_start": d["lean_start"],
            "offer_lean": d["offer_lean"], "default_lean": d["default_lean"], "parent_compactions": compactions,
            "summarizer": s.key, "summarizer_label": s.label, "summary_model": summary_model(conn)}


# ------------------------------------------------------------------ rendering
_WS_RE = re.compile(r"[ \t]+\n")


def _cut_text(text, head=TOOL_HEAD, tail=TOOL_TAIL):
    text = text or ""
    if len(text) <= head + tail + 40:
        return text
    return f"{text[:head]}\n[… {len(text) - head - tail:,} characters omitted …]\n{text[-tail:]}"


def render_prefix(conn, session_id, cut_seq=None, own_only=False):
    """The session's main-thread messages up to and including the cut, as text for a summariser:
    prompts and replies in full, thinking left out, each tool call as one line, tool results cut to a
    head and a tail, earlier compaction summaries in full. own_only: only the session's own messages (a
    fork's, after its inherited prefix); with cut_seq None, through the last message (merge back)."""
    from . import present
    cut = cut_seq if cut_seq is not None else 1 << 62
    rows = conn.execute(f"""
        SELECT m.seq, m.role, m.entry_id, b.position, b.block_type, b.text, b.tool_name, b.input_json, b.is_error
        FROM v_message m
        JOIN v_block b ON b.entry_id = m.entry_id
        LEFT JOIN cc_entry ce ON ce.entry_id = m.entry_id
        WHERE m.session_id = ? AND m.seq <= ? AND coalesce(ce.is_sidechain, 0) = 0 AND m.role <> 'meta'
          {"AND m.inherited = 0" if own_only else ""}
          AND m.entry_id NOT IN (SELECT entry_id FROM v_redundant_marker_entry)
        ORDER BY m.seq, b.position""", (session_id, cut)).fetchall()
    parts, cur_id, n = [], None, 0
    for r in rows:
        if r["entry_id"] != cur_id:
            cur_id = r["entry_id"]
            n += 1
            label = {"human": "USER", "assistant": "ASSISTANT", "tool_result": "TOOL RESULT",
                     "compact_summary": "EARLIER SUMMARY (the conversation was compacted here)",
                     "command": "USER (command)", "task_notification": "NOTE"}.get(r["role"], r["role"].upper())
            parts.append(f"\n## {label}\n")
        bt = r["block_type"]
        if bt == "text":
            t = present.clean_text(r["text"])
            if t:
                parts.append(t if r["role"] in ("human", "assistant", "compact_summary", "command") else _cut_text(t))
                parts.append("\n")
        elif bt == "tool_call":
            parts.append(f"(tool call) {r['tool_name'] or '?'} — {present.summarize_tool_input(r['tool_name'], r['input_json'])}\n")
        elif bt == "tool_result":
            parts.append(("(error) " if r["is_error"] else "") + _cut_text(r["text"]) + "\n")
        elif bt == "image":
            parts.append("[image]\n")
    text = _WS_RE.sub("\n", "".join(parts)).strip()
    if cut_seq is None:
        cut_seq = rows[-1]["seq"] if rows else 0
    return Prefix(session_id=session_id, cut_seq=cut_seq, text=text, chars=len(text), messages=n,
                  tokens_at_cut=context_at(conn, session_id, cut))

