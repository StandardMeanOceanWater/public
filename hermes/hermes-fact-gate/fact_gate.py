"""Fact-store write gate (deterministic; no LLM, no network, no database).

The gate reads one candidate record and returns a decision. It does not use
the network, open a database, write a file, or check the file system. Only
R14 looks at a date, and it uses the `today` that the caller passes; with a
fixed `today` the result does not depend on the clock.

Main function:
    check(item, *, today=None, preset="standard", ...) -> dict
    Returns {"verdict", "codes", "messages", "hits", "checked", "skipped",
    "action_hint"}.
    "hits" holds one entry for each match: {code, verdict, message}.
    verdict uses the most severe result: REJECT > WARN > PASS.
    "action_hint" tells the caller what to do after a block: ASK_OWNER (stop and
    ask the owner) or SELF_FIX (repair the format and retry).
"""
import argparse
import datetime
import hashlib
import json
import re
import sys

# ---------------------------------------------------------------- action groups (R1/R2/R25)
READ_ACTIONS = frozenset({
    "search", "probe", "related", "reason", "contradict", "history",
    "list", "stats", "export", "review", "entities", "enrich",
})
ID_ONLY_ACTIONS = frozenset({
    "end", "forget", "merge", "revert", "remove", "alias", "rename",
    "split", "delete_entity", "rebuild_entities", "update",
})
CONTENT_ACTIONS = frozenset({"add", "change", "correct"})
KNOWN_ACTIONS = READ_ACTIONS | ID_ONLY_ACTIONS | CONTENT_ACTIONS

# ---------------------------------------------------------------- presets & config
PRESETS = {
    "standard": {
        "max_cjk": 75,
        "max_words": 50,
        "require_origin": "warn",
        "cjk_body_policy": "allow",
        "body_language": "any",
        "enforce_pointer_format": False,
        "over_length_hint": "self_fix",
    },
    "strict": {
        "max_cjk": 50,
        "max_words": 30,
        "require_origin": "reject",
        "cjk_body_policy": "warn",
        "body_language": "any",
        "enforce_pointer_format": True,
        "over_length_hint": "ask_owner",
    },
}


def resolve_config(
    preset="standard",
    *,
    config=None,
    max_cjk=None,
    max_words=None,
    require_origin=None,
    cjk_body_policy=None,
    body_language=None,
    enforce_pointer_format=None,
    over_length_hint=None,
):
    """Merge preset defaults, optional config dict, and explicit keyword overrides."""
    if preset not in PRESETS:
        raise ValueError(f"Unknown preset: {preset!r}")
    cfg = dict(PRESETS[preset])
    if config is not None:
        if not isinstance(config, dict):
            raise TypeError(f"config must be a dict, got {type(config).__name__}")
        for k, v in config.items():
            if k in cfg and v is not None:
                cfg[k] = v
    overrides = {
        "max_cjk": max_cjk,
        "max_words": max_words,
        "require_origin": require_origin,
        "cjk_body_policy": cjk_body_policy,
        "body_language": body_language,
        "enforce_pointer_format": enforce_pointer_format,
        "over_length_hint": over_length_hint,
    }
    for k, v in overrides.items():
        if v is not None:
            cfg[k] = v
    return cfg


def gate_sha256():
    """Return the SHA-256 hex digest of this gate module."""
    with open(__file__, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


# ---------------------------------------------------------------- patterns
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_TERMINATOR = re.compile(r"[。！？]|[.!?](?=[\"'”’)』」]*(?:\s|$))")
_ABBREV_TAIL = re.compile(
    r"(?<![A-Za-z])(?:Mr|Mrs|Ms|Dr|Prof|Sr|Jr|St|vs|etc|Fig|No|Inc|Ltd|Co|Dept|approx|al|cf)\.$"
    r"|(?<![A-Za-z])(?:e\.g|i\.e|U\.S|U\.K|a\.m|p\.m|Ph\.D|M\.D)\.$",
    re.I,
)
_INITIAL_DOT = re.compile(r"(?<![A-Za-z])[A-Z]\.$")

_NEWLINE = re.compile(r"[\r\n]")
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]")
_URL_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://\S+")
_PATH_TOKEN = re.compile(r"(?:[A-Za-z]:)?(?:[A-Za-z0-9._-]+)?(?:[/\\][A-Za-z0-9._-]+)+")
_IDENT_TOKEN = re.compile(r"\b[A-Za-z0-9]+(?:_[A-Za-z0-9]+)+(?:\.[A-Za-z0-9_]+)*\b|\b[A-Za-z0-9]+(?:\.[A-Za-z0-9_]+){2,}\b", re.ASCII)
_WORD = re.compile(r"[A-Za-z][A-Za-z'\-]*")

_QUOTED_SPAN = re.compile(r'"[^"]*"|(?<!\w)\'[^\']*\'(?!\w)|`[^`]*`|「[^」]*」|『[^』]*』')
_POINTER_ALLOWED = re.compile(r"^\s*See:\s+(\S+?\.md)[)）\]\.。;；,，]?\s*$")

_QUESTION_PARTICLE = re.compile(r"[嗎吗呢][？?]?[\"'”’)』」]?\s*$")
_DIRECT_INTERROGATIVE = re.compile(r"(?:是否|是不是|有沒有|有無|可否|能否)")
_DECLARATIVE_PREDICATE = re.compile(
    r"(?:檢查|確認|驗證|測試|判斷|決定|查看|觀察|記錄|知道|了解|詢問|問|如果|若|倘若|無論|不管)"
)

_ABSOLUTE = re.compile(
    r"\b(all|always|never|every|definitively|proven|entirely|excluded|permanent)\b|"
    r"一律|全部(?![門门隊队落])|已證明|已排除|必然|從未|從來|絕不|永不|"
    r"常設(?![機机委仲法展館馆])|永久(?![磁居凍冻齒齿封中])|永續(?![發发經经能環环農农教社債债])",
    re.I,
)
_HEDGE = re.compile(
    r"\b(may|might|could|should|probably|perhaps|maybe|likely|seems?)\b|"
    r"可能|應該|大概|似乎|或許",
    re.I,
)
_MARK_INFERRED = re.compile(r"推測|未複驗|未證實|待查|待驗|unverified", re.I)
_RELATIVE = re.compile(
    r"今天|昨天|明天|上週|下週|上周|下周|最近|目前|(?<![表出發體實])現在|"
    r"\b(today|yesterday|tomorrow|recently)\b",
    re.I,
)
_HEARSAY = re.compile(r"據說|聽說|據報導|據悉|reportedly", re.I)

_GLOSS = re.compile(r"[(（][^()（）]*[)）]")
_MAX_GLOSS_CJK = 24
_MAX_GLOSS_CJK_TOTAL = 40

_ORIGINS = ("said", "confirmed", "inferred")
_MAX_CONTENT = 1000


def _sentence_ends(content):
    """List the real sentence ends (R6)."""
    ends = []
    for match in _TERMINATOR.finditer(content):
        tok = match.group(0)
        pos = match.start()
        if tok == ".":
            # Ignore ellipsis (.. or ...)
            if (pos > 0 and content[pos - 1] == ".") or (
                pos + 1 < len(content) and content[pos + 1] == "."
            ):
                continue
            tail = content[max(0, pos - 12):pos + 1]
            if _ABBREV_TAIL.search(tail):
                continue
            # Ignore single-letter uppercase initial before space + uppercase (e.g. "A. Person")
            # unless preceded by another abbreviation/initial like "Dr. Li."
            if _INITIAL_DOT.search(tail):
                after = content[pos + 1:]
                m_next = re.match(r"^\s+([A-Z])", after)
                if m_next:
                    continue
        elif tok in ("。", "！", "？"):
            # Ignore CJK end mark inside a quote when outer sentence continues on same line
            after = content[pos + 1:]
            if after and after[0] in ("」", "』", "”", "’"):
                rest = after[1:].lstrip()
                if rest and not rest.startswith(("\n", "\r")):
                    continue
        ends.append(match)
    return ends


def _verdict_rank(v):
    return {"PASS": 0, "WARN": 1, "REJECT": 2}.get(v, 2)


class _Report:
    """Collect the rule hits. The most severe verdict wins."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.verdict = "PASS"
        self.codes = []
        self.messages = []
        self.hits = []
        self.checked = []
        self.skipped = []

    def hit(self, code, verdict, message):
        if code not in self.codes:
            self.codes.append(code)
        self.messages.append(f"{code} {message}")
        self.hits.append({"code": code, "verdict": verdict, "message": message})
        if _verdict_rank(verdict) > _verdict_rank(self.verdict):
            self.verdict = verdict

    def did(self, code):
        if code not in self.checked:
            self.checked.append(code)

    def as_dict(self):
        ask_owner = False
        if self.verdict == "REJECT":
            for h in self.hits:
                if h.get("verdict") != "REJECT":
                    continue
                c = h.get("code")
                if c == "R5":
                    ask_owner = True
                    break
                if c == "R7" and self.cfg.get("over_length_hint") == "ask_owner":
                    ask_owner = True
                    break
        return {
            "verdict": self.verdict,
            "codes": list(self.codes),
            "messages": list(self.messages),
            "hits": list(self.hits),
            "checked": list(self.checked),
            "skipped": list(self.skipped),
            "action_hint": "ASK_OWNER" if ask_owner else "SELF_FIX",
        }


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _iso_date(text):
    """Accept only a calendar date that exists."""
    try:
        return datetime.date.fromisoformat(str(text).strip())
    except (ValueError, TypeError):
        return None


def _base_today(today):
    parsed = _iso_date(today) if today is not None else None
    return parsed or datetime.date.today()


def _date_year_ok(text, today):
    parsed = _iso_date(text)
    if parsed is None:
        return False
    return datetime.date(1900, 1, 1) <= parsed <= _base_today(today)


def _valid_pointer_target(target):
    """Validate relative .md pointer target (no schemes, traversal, or drive letters)."""
    if not target or "://" in target:
        return False
    if target.startswith(("/", "\\", "~")):
        return False
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", target):
        return False
    if "\\" in target or any(ch.isspace() for ch in target):
        return False
    if not target.endswith(".md"):
        return False
    parts = target.split("/")
    for seg in parts:
        if not seg or seg in (".", ".."):
            return False
    return True


def _count_words(content):
    """Collapse URLs, file paths, and snake_case/dotted identifiers to 1 token each."""
    collapsed = _URL_TOKEN.sub(" token ", content)
    collapsed = _PATH_TOKEN.sub(" token ", collapsed)
    collapsed = _IDENT_TOKEN.sub(" token ", collapsed)
    return len(_WORD.findall(collapsed))


def _is_question(stripped):
    if stripped.endswith(("?", "？")):
        return True
    if stripped.startswith("請問"):
        return True
    if _QUESTION_PARTICLE.search(stripped):
        return True
    if _DIRECT_INTERROGATIVE.search(stripped) and not _DECLARATIVE_PREDICATE.search(stripped):
        return True
    return False


def _content_rules(content, item, rep):
    """R3-R12, R24, R26, R28: the sentence itself."""
    cfg = rep.cfg
    if _blank(content):
        rep.did("R3")
        rep.hit("R3", "REJECT", "EMPTY_CONTENT: add, change, correct, and update need a body")
        return
    rep.did("R3")
    if not isinstance(content, str):
        rep.did("R4")
        rep.hit("R4", "REJECT",
                f"CONTENT_SIZE: the body must be a string, got {type(content).__name__}")
        return
    rep.did("R4")
    if len(content) > _MAX_CONTENT:
        rep.hit("R4", "REJECT",
                f"CONTENT_SIZE: the body has {len(content)} characters "
                f"(limit {_MAX_CONTENT})")

    # R26 language / gloss check
    rep.did("R26")
    bare = _GLOSS.sub("", content)
    bare_cjk = _CJK.findall(bare)
    gloss_ok = True
    if bare_cjk:
        if cfg["cjk_body_policy"] == "warn" or cfg["body_language"] == "en":
            rep.hit("R26", "WARN",
                    f"CHINESE_BODY: the body holds {len(bare_cjk)} CJK characters. "
                    "Check that the subject is named.")
    else:
        gloss_total = 0
        for span in _GLOSS.findall(content):
            inside = _CJK.findall(span)
            gloss_total += len(inside)
            if len(inside) > _MAX_GLOSS_CJK:
                gloss_ok = False
                rep.hit("R26", "WARN",
                        f"GLOSS_TOO_LONG: one note holds {len(inside)} CJK "
                        f"characters (limit {_MAX_GLOSS_CJK})")
                break
        if gloss_total > _MAX_GLOSS_CJK_TOTAL:
            gloss_ok = False
            rep.hit("R26", "WARN",
                    f"GLOSS_TOO_LONG: the notes hold {gloss_total} CJK "
                    f"characters in total (limit {_MAX_GLOSS_CJK_TOTAL})")

    # R28 pointer format (strip quoted spans first)
    rep.did("R28")
    unquoted = _QUOTED_SPAN.sub(" ", content)
    if cfg["enforce_pointer_format"]:
        for m in re.finditer(r"(?<![A-Za-z0-9_])See:", unquoted):
            seg = unquoted[m.start():].splitlines()[0].strip()
            pm = _POINTER_ALLOWED.match(seg)
            if not pm or not _valid_pointer_target(pm.group(1)):
                rep.hit("R28", "REJECT",
                        "POINTER_FORMAT: %r is not accepted. The one form is "
                        "`See: <relative path>.md`: no absolute path, no missing "
                        "extension." % seg[:40])

    variant = None
    for m in re.finditer(r"(?i)\bsee\s+also\b|\bsee\s*:", unquoted):
        if unquoted[m.start():m.start() + 4] == "See:":
            continue
        variant = m
        break
    if variant:
        seg = unquoted[variant.start():].splitlines()[0].strip()
        rep.hit("R28", "WARN",
                "POINTER_VARIANT: %r is not the one pointer form. Write "
                "`See: <relative path>.md`. This is a warning for now."
                % seg[:40])

    # R5 question
    rep.did("R5")
    stripped = content.strip()
    if _is_question(stripped):
        rep.hit("R5", "REJECT", "NOT_A_FACT_QUESTION: this is a question, not a fact")

    # R6 one sentence for each fact
    rep.did("R6")
    ends = _sentence_ends(content)
    if len(ends) >= 2 or _NEWLINE.search(content):
        where = f"{len(ends)} end marks" if len(ends) >= 2 else "a line break"
        rep.hit("R6", "WARN",
                f"SPLIT_SENTENCE: {where}. The record looks like two facts. "
                "Split it when you can; this rule warns and does not block.")

    # R7 length (weighted integer math; exclude CJK _GLOSS only when body is non-CJK and glosses fit limits)
    rep.did("R7")
    max_cjk = cfg["max_cjk"]
    max_words = cfg["max_words"]
    if not bare_cjk and gloss_ok:
        cjk = 0
        words = _count_words(content)
    else:
        cjk = len(_CJK.findall(content))
        words = _count_words(content)

    over = None
    if cjk > max_cjk:
        over = f"{cjk} CJK characters (limit {max_cjk})"
    elif words > max_words:
        over = f"{words} English words (limit {max_words})"
    elif cjk > 0 and words > 0 and (cjk * max_words + words * max_cjk > max_cjk * max_words):
        over = f"combined length ({cjk} CJK + {words} words exceeds budget {max_cjk}/{max_words})"

    if over:
        is_new_add = (item.get("action") == "add" and item.get("supersedes") is None)
        rep.hit("R7", "REJECT" if is_new_add else "WARN",
                f"TOO_LONG: {over}. Split the fact into two records; do not "
                "compress the meaning.")

    # R8 unsupported absolute words
    rep.did("R8")
    absolute = _ABSOLUTE.search(content)
    if absolute:
        rep.hit("R8", "WARN",
                f"UNSUPPORTED_ABSOLUTE: the unsupported absolute word "
                f"'{absolute.group(0)}'")

    # R9 hedge word on an assertion
    rep.did("R9")
    hedge = _HEDGE.search(content)
    if hedge and item.get("origin") in ("said", "confirmed") \
            and not _MARK_INFERRED.search(content):
        rep.hit("R9", "WARN",
                f"HEDGE_ON_ASSERTION: a stated fact uses the hedge word "
                f"'{hedge.group(0)}'")

    # R10 inference is not marked
    rep.did("R10")
    if item.get("origin") == "inferred" and not _MARK_INFERRED.search(content):
        rep.hit("R10", "WARN",
                "MARK_INFERRED: origin=inferred needs an uncertainty marker "
                "(write 'unverified')")

    # R12 relative time
    rep.did("R12")
    rel = _RELATIVE.search(content)
    if rel:
        rep.hit("R12", "WARN",
                f"RELATIVE_TIME: '{rel.group(0)}' needs an absolute date")

    # R24 second-hand report
    rep.did("R24")
    hearsay = _HEARSAY.search(content)
    if hearsay:
        rep.hit("R24", "WARN",
                f"ATTRIBUTE_SOURCE: '{hearsay.group(0)}' needs the name of the source")


def _date_rules(item, today, rep):
    """R13/R14."""
    rep.did("R13")
    rep.did("R14")
    parsed_dates = {}
    base = _base_today(today)
    for field in ("valid_from", "valid_to"):
        value = item.get(field)
        if value is None or (isinstance(value, str) and value == ""):
            continue
        parsed = _iso_date(value)
        if not isinstance(value, str) or not _DATE.match(value.strip()) or parsed is None:
            rep.hit("R13", "REJECT",
                    f"DATE_FORMAT: {field}={value!r} is not a real date in "
                    "YYYY-MM-DD form")
            continue
        parsed_dates[field] = parsed
        if not _date_year_ok(value.strip(), today):
            rep.hit("R14", "REJECT",
                    f"DATE_RANGE: {field}={value!r} is outside "
                    f"1900-01-01..{base.isoformat()}")

    if "valid_from" in parsed_dates and "valid_to" in parsed_dates:
        if parsed_dates["valid_to"] < parsed_dates["valid_from"]:
            rep.hit("R14", "REJECT",
                    f"DATE_RANGE: valid_to={parsed_dates['valid_to'].isoformat()} "
                    f"is earlier than valid_from={parsed_dates['valid_from'].isoformat()}")


def _keyword_rules(item, rep):
    """R16: structural limits for keywords and tags."""
    rep.did("R16")
    keywords = item.get("keywords")
    if keywords is not None:
        if not isinstance(keywords, list):
            rep.hit("R16", "REJECT", "KEYWORDS_LIMIT: keywords must be a list")
        else:
            if len(keywords) > 12:
                rep.hit("R16", "REJECT", f"KEYWORDS_LIMIT: {len(keywords)} items (limit 12)")
            for k in keywords:
                if not isinstance(k, str) or not k.strip():
                    rep.hit("R16", "REJECT", "KEYWORDS_LIMIT: each keyword must be a non-empty string")
                    break
                if len(k) > 40:
                    rep.hit("R16", "REJECT",
                            "KEYWORDS_LIMIT: one keyword is longer than 40 characters: "
                            f"{k[:20]}...")
                    break

    if "tags" in item and item.get("tags") is not None:
        tags = item.get("tags")
        if not isinstance(tags, str):
            rep.hit("R16", "REJECT", "KEYWORDS_LIMIT: tags must be a string")
        elif tags == "":
            pass
        elif not tags.strip():
            rep.hit("R16", "REJECT", "KEYWORDS_LIMIT: tags must not be whitespace-only")
        else:
            parts = [t.strip() for t in tags.split(",") if t.strip()]
            if len(parts) > 12:
                rep.hit("R16", "REJECT", f"KEYWORDS_LIMIT: {len(parts)} tags (limit 12)")
            for t in parts:
                if len(t) > 40:
                    rep.hit("R16", "REJECT",
                            "KEYWORDS_LIMIT: one tag is longer than 40 characters: "
                            f"{t[:20]}...")
                    break


def _source_rules(item, rep, *, allow_empty=False):
    """R19: origin records who stands behind the fact."""
    origin = item.get("origin")
    rep.did("R19")
    if allow_empty and (origin is None or origin == ""):
        return
    if origin in _ORIGINS:
        return
    policy = rep.cfg.get("require_origin", "warn")
    if policy == "off":
        return
    if policy == "reject":
        rep.hit("R19", "REJECT",
                "ORIGIN_MISSING: origin is necessary and must be one of said, "
                f"confirmed, inferred (got {origin!r})")
    else:
        rep.hit("R19", "WARN",
                "ORIGIN_MISSING: origin should be one of said, confirmed, "
                f"inferred (got {origin!r})")


def check(
    item,
    *,
    today=None,
    preset="standard",
    config=None,
    max_cjk=None,
    max_words=None,
    require_origin=None,
    cjk_body_policy=None,
    body_language=None,
    enforce_pointer_format=None,
    over_length_hint=None,
):
    """Check one candidate record against the deterministic fact-store rules."""
    cfg = resolve_config(
        preset,
        config=config,
        max_cjk=max_cjk,
        max_words=max_words,
        require_origin=require_origin,
        cjk_body_policy=cjk_body_policy,
        body_language=body_language,
        enforce_pointer_format=enforce_pointer_format,
        over_length_hint=over_length_hint,
    )
    rep = _Report(cfg)
    if not isinstance(item, dict):
        rep.hit("R2", "REJECT",
                f"UNKNOWN_ACTION: item must be a dict, got {type(item).__name__}")
        rep.skipped = ["R3-R28"]
        return rep.as_dict()

    action = item.get("action")
    rep.did("R2")
    if not isinstance(action, str) or action not in KNOWN_ACTIONS:
        rep.hit("R2", "REJECT",
                f"UNKNOWN_ACTION: {action!r} is not a known action (fail closed)")
        rep.skipped = ["R3-R28"]
        return rep.as_dict()

    rep.did("R1")
    if action in READ_ACTIONS:
        rep.hit("R1", "PASS",
                f"SKIP_READ: {action} is a read action; no body check")
        rep.skipped = ["R3-R28"]
        return rep.as_dict()

    if action == "update" and item.get("content") is not None:
        _content_rules(item.get("content"), item, rep)
        _keyword_rules(item, rep)
        _date_rules(item, today, rep)
        _source_rules(item, rep)
        return rep.as_dict()

    rep.did("R25")
    if action in ID_ONLY_ACTIONS:
        rep.hit("R25", "PASS",
                f"NOT_CONTENT_WRITE: {action} uses an id or an index only; the "
                "database owns the semantics")
        if action == "update":
            _keyword_rules(item, rep)
            if item.get("valid_from") is not None or item.get("valid_to") is not None:
                _date_rules(item, today, rep)
            origin = item.get("origin")
            if origin is not None and origin != "" and origin not in _ORIGINS:
                _source_rules(item, rep)
            rep.skipped = ["R3-R12", "R24", "R26", "R28"]
        elif action == "end":
            _date_rules(item, today, rep)
            rep.skipped = ["R3-R12", "R16-R24", "R26", "R28"]
        elif action == "merge":
            _keyword_rules(item, rep)
            rep.skipped = ["R3-R15", "R17-R28"]
        else:
            rep.skipped = ["R3-R28"]
        return rep.as_dict()

    if action == "correct" and item.get("content") is None:
        rep.did("R3")
        if _blank(item.get("valid_from")):
            rep.hit("R3", "REJECT",
                    "EMPTY_CONTENT: correct without content requires valid_from")
        _keyword_rules(item, rep)
        _date_rules(item, today, rep)
        _source_rules(item, rep, allow_empty=True)
        return rep.as_dict()

    _content_rules(item.get("content"), item, rep)
    _keyword_rules(item, rep)
    _date_rules(item, today, rep)
    _source_rules(item, rep)
    return rep.as_dict()


# ---------------------------------------------------------------- CLI
def _build_item(args):
    if args.item:
        text = args.item
        if text.startswith("@"):
            with open(text[1:], encoding="utf-8") as fh:
                return json.load(fh)
        return json.loads(text)
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            data = json.load(fh)
        data.setdefault("action", "add")
        if "tags" in data and "keywords" not in data:
            tags = data.pop("tags")
            if isinstance(tags, str):
                data["keywords"] = [t.strip() for t in tags.split(",") if t.strip()]
            elif isinstance(tags, list):
                data["keywords"] = tags
        return data
    keywords = [k.strip() for k in (args.tags or "").split(",") if k.strip()]
    return {
        "action": "add",
        "content": args.content,
        "origin": args.origin,
        "keywords": keywords or None,
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="fact-store write gate")
    ap.add_argument("--content")
    ap.add_argument("--origin")
    ap.add_argument("--source", default=None,
                    help="accepted for compatibility; the gate does not read it")
    ap.add_argument("--tags", default="")
    ap.add_argument("--file", default=None)
    ap.add_argument("--item", default=None, help="full item JSON, or @filename")
    ap.add_argument("--today", default=None)
    ap.add_argument("--preset", choices=("standard", "strict"), default="standard")
    ap.add_argument("--max-cjk", type=int, default=None)
    ap.add_argument("--max-words", type=int, default=None)
    ap.add_argument("--require-origin", choices=("reject", "warn", "off"), default=None)
    ap.add_argument("--cjk-body-policy", choices=("allow", "warn"), default=None)
    ap.add_argument("--body-language", choices=("any", "en"), default=None)
    ap.add_argument("--enforce-pointer-format", dest="enforce_pointer_format",
                    action="store_true", default=None)
    ap.add_argument("--no-enforce-pointer-format", dest="enforce_pointer_format",
                    action="store_false")
    ap.add_argument("--over-length-hint", choices=("self_fix", "ask_owner"), default=None)
    ap.add_argument("--json", action="store_true",
                    help="print the decision as one JSON line on stdout")
    args = ap.parse_args(argv)

    try:
        item = _build_item(args)
    except (OSError, ValueError) as exc:
        if args.json:
            print(json.dumps({
                "decision": "block",
                "verdict": "REJECT",
                "codes": ["R2"],
                "reason": f"cannot read the item: {exc}",
            }, ensure_ascii=False))
        else:
            print(f"[REJECT] R2 cannot read the item: {type(exc).__name__}: {exc}")
        return 1

    result = check(
        item,
        today=args.today,
        preset=args.preset,
        max_cjk=args.max_cjk,
        max_words=args.max_words,
        require_origin=args.require_origin,
        cjk_body_policy=args.cjk_body_policy,
        body_language=args.body_language,
        enforce_pointer_format=args.enforce_pointer_format,
        over_length_hint=args.over_length_hint,
    )

    if args.json:
        print(json.dumps({
            "decision": "block" if result["verdict"] == "REJECT" else "allow",
            "verdict": result["verdict"],
            "codes": result["codes"],
            "action_hint": result["action_hint"],
            "reason": " | ".join(result["messages"])[:400],
        }, ensure_ascii=False))
    else:
        for hit in result["hits"] or [{"verdict": "PASS", "code": "-",
                                       "message": "(no rule matched)"}]:
            print(f"[{hit['verdict']}] {hit['code']} {hit['message']}")
        print(f"VERDICT: {result['verdict']}"
              + (" (warnings only; the record still stores)"
                 if result["verdict"] == "WARN" else ""))

    return {"PASS": 0, "WARN": 2, "REJECT": 1}[result["verdict"]]


if __name__ == "__main__":
    sys.exit(main())
