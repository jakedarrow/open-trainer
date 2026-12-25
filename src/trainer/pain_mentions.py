"""Find possible pain in a check-in reply, and say whether a tracked concern covers it.

A prompt for the coach, never a record: nothing here creates, changes or clears a
concern. The full reply is always shown beside it, and "nothing found" does not
mean "no pain". A phrase counts as denied only when every word between the "no"
and the symptom is one that keeps the denial going ("no shoulder or knee pain");
anything unfamiliar in between leaves it flagged, so the mistakes lean towards
asking.

Each sentence is first split into statements, so a "no" or a 0/10 about one thing
never answers for the next ("knee 0/10, wrist hurt").
"""

import re

from trainer.injury_taxonomy import REGION_ALIASES, resolve_canonical_region

# Body words beyond the canonical regions. The value is the regions a tracked
# concern could have for the same place; empty matches on the word alone.
EXTRA_PARTS = {
    "back": ("lumbar_spine", "thoracic_spine"),
    "forearm": (),
    "bicep": (),
    "tricep": (),
    "shin": (),
    "foot": (),
    "heel": (),
    "toe": (),
    "arch": (),
    "glute": (),
    "thumb": (),
    "finger": (),
    "rib": (),
    "jaw": (),
}
# Ordinary training soreness or tightness here is not worth a question.
MUSCLES = {
    "hamstrings",
    "quadriceps",
    "pectorals",
    "calves_achilles",
    "trapezius_rhomboids",
}
# Two of each, so "knees" and "both knees" mean left and right.
PAIRED = {
    "shoulder",
    "knee",
    "hip",
    "elbow",
    "wrist",
    "ankle",
    "forearm",
    "shin",
    "foot",
    "heel",
}
MUSCLE_WORDS = {"bicep", "tricep", "glute"}
JOINT_WORDS = {"chest", "achilles"}  # in a muscle region, but always worth asking

_ALIASES = {a for a in REGION_ALIASES if "_" not in a}
_WORDS = "|".join(
    sorted(
        (re.escape(w) for w in _ALIASES | set(EXTRA_PARTS) | {"feet"}),
        key=len,
        reverse=True,
    )
)
# "leg curls", "chest press": an exercise, not a body part.
_EXERCISE = (
    r"(?:raise|press|curl|extension|thrust|squat|row|fly|flye|flies|bridge|day|"
    r"machine|pulldown|pushdown|workout|exercise|opener|circle|stretch)(?:s|es)?\b"
)
PART = re.compile(
    rf"\b(?:(?P<side>left\s+and\s+right|right\s+and\s+left|left|right|both|l|r)\s+)?(?P<word>{_WORDS})(?:e?s)?\b"
    rf"(?!\s+{_EXERCISE})",
    re.I,
)
# "back" is mostly an adverb or a squat, so it needs a body-part context.
_BACK_BEFORE = re.compile(r"\b(?:my|the|left|right|and|or|no|any)\s+$", re.I)
_BACK_AFTER = re.compile(
    r"\s+(?:is|was|has|had|feels?|felt|hurts?|pain|ache[sd]?|aching|pinch\w*|"
    r"tight\w*|sore\w*|stiff\w*|spasm\w*|strain\w*|muscle|injury|issues?|problems?|"
    r"tweak\w*|twinge\w*|acting|bother\w*)\b",
    re.I,
)

# Means pain on its own.
_HARD = (
    r"pain(?:s|ful|fully)?|hurt(?:s|ing)?|ach(?:e|es|ed|y|ing)|injur(?:y|ies|ed)|"
    r"twing(?:e|es|ed|ing)|numb(?:ness)?|tingl\w+|swollen|swelling|discomfort|"
    r"bother(?:s|ed|ing)?|bug(?:s|ged|ging)\s+me"
)
# Means pain only beside a body part ("tweaked the supersets" is not).
_BESIDE_PART = (
    r"pinch(?:es|ed|ing|y)?|tweak(?:s|ed|y)?|strain(?:ed)?|pulled|sting(?:s|ing)?|"
    r"stung|cramp(?:s|ed|ing)?|spasm(?:s|ed)?|flar(?:e|ed|ing)(?:\s+up)?|"
    r"acting\s+up|irritat(?:ed|ion)|(?<!non-)(?:issue|problem)s?|drama|trouble|"
    r"limited\s+range|gave\s+out"
)
# Worth a question for a joint, normal for a trained muscle.
_JOINT_ONLY = (
    r"sore(?:ness)?|tight(?:ness)?|stiff(?:ness)?|weak|funny|wonky|unstable|"
    r"popp(?:ed|ing)|click(?:s|ed|ing)"
)
SYMPTOM = re.compile(
    rf"\b(?:(?P<hard>{_HARD})|(?P<beside>{_BESIDE_PART})|(?P<joint>{_JOINT_ONLY}))\b",
    re.I,
)
_NUMBER = {
    w: n
    for n, w in enumerate(
        "zero one two three four five six seven eight nine ten".split()
    )
}
SCORE = re.compile(
    rf"(?<![\d./])(?P<n>\d+(?:\.\d+)?|\.\d+|{'|'.join(_NUMBER)})\s*(?:/|out\s+of)\s*(?:10|ten)\b",
    re.I,
)
_EFFORT = re.compile(r"\b(?:effort|rpe|exertion|intensity)\b", re.I)

_CLAUSE = re.compile(
    r"(?<=[.!?;])\s+|\n+|\s+-+\s+|\s*[—–]\s*|,?\s*\b(?:but|although|though|however|except)\b",
    re.I,
)
# An answer before the statement ("No, my hip hurt"), not a denial of it.
_ANSWER = re.compile(
    r"^\s*(?:no|nope|nah|yes|yeah|yep)\b\s*(?:,|(?=(?:my|the|it|i)\b))\s*", re.I
)
_BREAK = re.compile(r",(?:\s*and\b)?|\band\b", re.I)
# "No pain, stiffness or swelling": one denied list, not three statements.
_NOUN = (
    r"(?:pains?|aches?|soreness|tightness|stiffness|swelling|numbness|discomfort|"
    r"weakness|issues?|problems?|twinges?|pinching|tingling|drama)"
)
_DENIED_LIST = re.compile(
    rf"\s*(?:[a-z]+\s+){{0,2}}{_NOUN}\s*(?:,\s*(?:[a-z]+\s+){{0,2}}{_NOUN}\s*)*,?\s*\b(?:or|nor)\b"
    rf"\s+(?:[a-z]+\s+){{0,2}}{_NOUN}\b",
    re.I,
)
_NEGATOR = re.compile(
    r"\b(?:no|zero|without|none|nor|never|not|cannot|[a-z]+n't)\b(?!\s*(?:/|out\s+of))",
    re.I,
)
# Words that keep a denial running from the "no" to the symptom.
_CARRY = re.compile(
    rf"(?:\s|,|/|\b(?:or|nor|and|any|a|an|the|my|in|of|at|all|left|right|both|either|"
    rf"have|had|having|feel|felt|feeling|get|got|getting|notice|noticed|experience|"
    rf"experienced|really|even|actually|real|new|more|other|further|joint|joints|"
    rf"muscle|{_WORDS})(?:e?s)?\b)*",
    re.I,
)
# After a denied symptom, only the rest of the same list is denied.
_CARRY_LIST = re.compile(
    rf"\s*(?:(?:,|/|,?\s*\b(?:or|nor)\b)(?:\s|\b(?:any|left|right|joint|muscle|"
    rf"{_WORDS})(?:e?s)?\b)*)?\s*",
    re.I,
)
# "No pain until the last set" means there was pain.
_UNTIL = re.compile(r"\b(?:until|till|til|at first|initially)\b", re.I)
_FREE = re.compile(r"\s*-?\s*free\b", re.I)
_CLEAR_AFTER = re.compile(
    r"\s*(?:(?:level|score)?\s*(?:was|is|:|=|-)?\s*(?:none|zero|nil|0(?![\d.]|/[1-9]))\b)",
    re.I,
)


def _text(text):
    return text.replace("’", "'").replace("‘", "'")


def _statements(text):
    """The text as separate statements, so each denial or score stays with its own."""
    for clause in _CLAUSE.split(_text(text)):
        rest = _ANSWER.sub("", (clause or "").strip())
        start = 0
        for m in _BREAK.finditer(rest):
            left, right = rest[start : m.start()], rest[m.end() :]
            if not (_reports(left) and _reports(right)):
                continue
            if _DENIED_LIST.match(right) and _NEGATOR.search(left):
                continue
            yield left.strip()
            start = m.end()
        if rest[start:].strip():
            yield rest[start:].strip()


def _reports(text):
    return bool(SYMPTOM.search(text) or SCORE.search(text))


def _singular(word):
    if word == "feet":
        return "foot"
    known = _ALIASES | set(EXTRA_PARTS)
    return word[:-1] if word.endswith("s") and word[:-1] in known else word


def _regions(word):
    region = REGION_ALIASES.get(word)
    return (region,) if region else EXTRA_PARTS.get(word, ())


def _parts(clause):
    found = []
    for m in PART.finditer(clause):
        word = _singular(m["word"].lower())
        if (
            word == "back"
            and not m["side"]
            and not (
                _BACK_BEFORE.search(clause[: m.start()])
                or _BACK_AFTER.match(clause[m.end() :])
            )
        ):
            continue
        side = (m["side"] or "").lower()
        plural = m[0].lower().endswith(("s", "feet"))
        if side in ("left", "l"):
            sides = ("left",)
        elif side in ("right", "r"):
            sides = ("right",)
        elif side or (plural and word in PAIRED):
            sides = ("left", "right")
        else:
            sides = (None,)
        regions = _regions(word)
        found.append(
            {
                "word": word,
                "sides": sides,
                "regions": regions,
                "muscle": word in MUSCLE_WORDS
                or (bool(MUSCLES & set(regions)) and word not in JOINT_WORDS),
                "span": m.span(),
            }
        )
    return found


def _until(clause, end):
    """ "... until the last set", said of the symptom that ends at `end`."""
    comma = clause.find(",", end)
    return _UNTIL.search(clause, end, comma if comma >= 0 else len(clause))


def _denied(clause, start, end, symptoms):
    """True when the symptom at `start` is ruled out by a "no" or a zero."""
    if _until(clause, end):
        return False
    negators = [m for m in _NEGATOR.finditer(clause, 0, start)]
    if _FREE.match(clause, end):
        return not negators or not _CARRY.fullmatch(clause, negators[-1].end(), start)
    if _CLEAR_AFTER.match(clause, end):
        return True
    if not negators:
        return False
    at = negators[-1].end()
    between = [s for s in symptoms if at <= s.start() < start]
    if between:
        # The earlier symptom has to be denied too, and this one a list item after it.
        previous = between[-1]
        return bool(
            _CARRY_LIST.fullmatch(clause, previous.end(), start)
            and _denied(clause, previous.start(), previous.end(), symptoms)
        )
    return bool(_CARRY.fullmatch(clause, at, start))


def _distance(a, b):
    return max(a[0] - b[1], b[0] - a[1], 0)


def _scores(clause, parts, symptoms):
    """Pain scores in the clause as (value, span), leaving out effort."""
    scores = list(SCORE.finditer(clause))
    others = [p["span"] for p in parts] + [m.span() for m in symptoms]
    effort = set()
    for word in _EFFORT.finditer(clause):
        if not scores:
            break
        near = min(scores, key=lambda m: _distance(m.span(), word.span()))
        # "knee 3/10 with low effort" scores the knee.
        away = _distance(near.span(), word.span())
        if all(_distance(near.span(), o) >= away for o in others):
            effort.add(near.span())
    found = []
    for m in scores:
        if m.span() not in effort:
            n = m["n"].lower()
            found.append((float(_NUMBER.get(n, n)), m.span()))
    return found


def _named(clause, parts, span):
    """The nearest body part, plus any joined to it ("left knee and right ankle")."""
    if not parts:
        return []
    near = min(range(len(parts)), key=lambda i: _distance(parts[i]["span"], span))
    # "pain in my hip" names the hip, whatever comes before it.
    after = re.compile(
        r"\s*(?:pains?\s+)?(?:in|on|at)\s+(?:my\s+|the\s+)?", re.I
    ).match(clause, span[1])
    if after:
        starts = [p["span"][0] for p in parts]
        near = starts.index(after.end()) if after.end() in starts else near
    group = [near]
    joined = re.compile(r"\s*(?:,|/|and|or|&)?\s*(?:and|or)?\s*(?:my|the)?\s*", re.I)
    for step in (-1, 1):
        i = near
        while 0 <= i + step < len(parts):
            a, b = sorted((i, i + step))
            if not joined.fullmatch(clause, parts[a]["span"][1], parts[b]["span"][0]):
                break
            i += step
            group.append(i)
    return [parts[i] for i in sorted(group)]


def pain_mentions(text):
    """[{part, side, quote}] for each thing in `text` that may be pain.

    `part` is None when the statement names no body part. `quote` is the
    athlete's own words.
    """
    result, seen = [], set()
    for clause in _statements(text):
        symptoms = list(SYMPTOM.finditer(clause))
        parts = _parts(clause)
        scores = _scores(clause, parts, symptoms)
        hits = [span for value, span in scores if value > 0 and (parts or symptoms)]
        for m in symptoms:
            named = _named(clause, parts, m.span())
            if m["beside"] and not named:
                continue
            if m["joint"] and all(p["muscle"] for p in named):
                continue
            if _denied(clause, m.start(), m.end(), symptoms):
                continue
            near = min(scores, key=lambda s: _distance(s[1], m.span()), default=None)
            if near and near[0] == 0 and not _until(clause, m.end()):
                continue
            hits.append(m.span())
        for span in hits:
            named = _named(clause, parts, span)
            for part, side in [(p["word"], s) for p in named for s in p["sides"]] or [
                (None, None)
            ]:
                if (part, side, clause) not in seen:
                    seen.add((part, side, clause))
                    result.append({"part": part, "side": side, "quote": clause})
    return result


def _covers(record, mention):
    """A concern record covers a mention: same place, and not the other side."""
    # `region` is free text, so it may be a canonical key or the athlete's own word.
    raw = _singular(str(record.get("region") or "").lower().strip())
    word = _singular(raw.split("_")[-1].split(" ")[-1])
    canonical = resolve_canonical_region(raw)
    places = {canonical} if canonical else set(_regions(word))
    same = mention["part"] == word or places & set(_regions(mention["part"]))
    sides = {record.get("side"), mention["side"]}
    return bool(same) and not {"left", "right"} <= sides


def check(text, records):
    """`pain_mentions`, each compared with the tracker's records.

    `records` maps concern_id to an injury_phases_v1 record. `status`:
    - tracked: an active concern covers it.
    - untracked: none does. Propose tracking it. `cleared_concern_ids` lists
      cleared concerns in the same place, which it may be a return of.
    - unclear: no body part named, so ask what they meant.
    """
    result = []
    for m in pain_mentions(text):
        if m["part"] is None:
            result.append({**m, "status": "unclear"})
            continue
        ids = sorted(cid for cid, r in records.items() if _covers(r, m))
        active = [c for c in ids if records[c].get("phase") != "cleared"]
        if active:
            result.append({**m, "status": "tracked", "concern_ids": active})
        else:
            result.append({**m, "status": "untracked", "cleared_concern_ids": ids})
    return result
