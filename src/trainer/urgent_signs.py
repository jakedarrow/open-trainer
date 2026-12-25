"""Spot a reply that needs a doctor, not a training answer.

Fixed rules, no model: the same words always get the same reply. A match never
diagnoses anything or changes the program. It replaces the normal acknowledgement
with one that says to stop and get seen, and `trainer replies list` shows it until
a coaching session closes it.

The rules lean towards flagging, and they can still miss things: no match does not
mean the athlete is fine.
"""

import re

from trainer.pain_mentions import (
    PART,
    SYMPTOM,
    _denied,
    _parts,
    _scores,
    _statements,
    _text,
)

SEVERE_PAIN = 8  # out of 10
LEVELS = ("emergency", "today", "before_training")  # most urgent first

_CANT = r"(?:can't|cannot|can\s+not|couldn't|could\s+not|unable\s+to)"
_PART = PART.pattern
_RESTING = r"(?!\s+(?:asleep|early|on\s+(?:the|my)\s+(?:couch|sofa|bed)|in\s+bed))"

# (level, what to call it, pattern)
_RULES = [
    (level, label, re.compile(pattern, re.I))
    for level, label, pattern in (
        (
            "emergency",
            "chest pain or pressure",
            r"\bchest\s+(?:was\s+|is\s+|has\s+|started\s+|felt\s+|feels\s+|got\s+)?"
            r"(?:pains?|pressure|tightness|tight|hurt(?:s|ing)?|heavy|heaviness)\b"
            r"|\b(?:pain|pressure|tightness)\s+(?:in|across|on)\s+(?:my\s+|the\s+)?chest\b",
        ),
        (
            "emergency",
            "fainting or nearly fainting",
            rf"\bfaint(?:ed|ing)?\b|\b(?:passed|passing|pass|blacked|blacking|black)\s+out\b{_RESTING}"
            rf"|\b(?:lost|losing)\s+consciousness\b|\bcollapsed\b{_RESTING}",
        ),
        (
            "emergency",
            "trouble breathing",
            rf"\b{_CANT}\s+(?:breathe|catch\s+my\s+breath|get\s+(?:any\s+|enough\s+)?air)\b"
            r"|\b(?:trouble|difficulty|struggl(?:ed|ing)|hard\s+time)\s+(?:with\s+|to\s+)?breath(?:e|ing)\b",
        ),
        (
            "emergency",
            "possible stroke signs",
            r"\bface\s+(?:is\s+|was\s+|started\s+)?droop\w*|\bslurr(?:ed|ing)\b"
            r"|\bworst\s+headache\b|\b(?:lost|losing)\s+(?:my\s+)?(?:vision|sight)\b"
            r"|\b(?:one|left|right)\s+side\s+(?:of\s+my\s+(?:body|face)\s+)?(?:is\s+|was\s+|went\s+)?numb\b",
        ),
        ("emergency", "a seizure", r"\bseizures?\b"),
        ("emergency", "coughing up blood", r"\bcough(?:ed|ing)?\s+(?:up\s+)?blood\b"),
        (
            "emergency",
            "loss of bladder or bowel control",
            r"\b(?:lost|losing|loss\s+of)\s+(?:control\s+of\s+(?:my\s+)?)?(?:bladder|bowels?)\b"
            r"|\bnumb(?:ness)?\s+(?:in\s+|around\s+)?(?:my\s+|the\s+)?(?:groin|saddle)\b",
        ),
        (
            "today",
            "not being able to put weight on it",
            rf"\b{_CANT}\s+(?:put\s+(?:any\s+|much\s+)?weight\s+(?:on|through)|bear\s+(?:any\s+)?weight|"
            r"stand\s+on\s+(?:it|my))\b",
        ),
        (
            "today",
            "a pop in the joint or muscle",
            r"\b(?:heard|felt|feel|hear)\s+(?:something\s+|it\s+|a\s+(?:loud\s+|big\s+)?)pop(?:ped|ping)?\b(?!\s+up)",
        ),
        (
            "today",
            "a possible break, tear or dislocation",
            r"\bdislocat\w+|\bfractur\w+|\bout\s+of\s+(?:its\s+|the\s+)?socket\b"
            rf"|\b(?:broke|broken|tore|torn|ruptured)\s+(?:my\s+|a\s+|the\s+)?(?:{_PART.replace('?P<side>', '?:').replace('?P<word>', '?:')}"
            r"|acl|mcl|meniscus|rotator\s+cuff|ligament|tendon|bone)\b",
        ),
        (
            "today",
            "a hit to the head",
            r"\b(?:hit|banged|smacked|bumped)\s+my\s+head\b|\bconcuss\w+",
        ),
        (
            "today",
            "very dark urine",
            r"\b(?:dark|brown|cola|tea|red|bloody)(?:[-\s]colou?red)?\s+(?:urine|pee|piss)\b"
            r"|\b(?:urine|pee|piss)\s+(?:is|was|looks?|looked)\s+(?:\w+\s+)?(?:dark|brown|red|cola|bloody)\b",
        ),
        (
            "before_training",
            "feeling dizzy or lightheaded",
            r"\bdizz(?:y|iness)\b|\blight[-\s]?headed(?:ness)?\b",
        ),
        (
            "before_training",
            "an unusual heartbeat",
            r"\bpalpitations?\b|\birregular\s+(?:heart\s*)?beats?\b"
            r"|\bheart\s+(?:was\s+|is\s+|kept\s+|started\s+)?(?:flutter\w*|skipp\w+|racing|raced)\b",
        ),
        (
            "before_training",
            "shortness of breath",
            r"\bshort(?:ness)?\s+of\s+breath\b",
        ),
    )
]
_POPPED = re.compile(r"\bpop(?:ped|ping)?\b(?!\s+(?:up|in|out|by|over)\b)", re.I)
_SWOLLEN = re.compile(r"\b(?:swollen|swelling|swelled|ballooned)\b", re.I)

_WAIT = (
    " I only check messages now and then, so don't wait for me. Your sessions are"
    " still on the calendar: skip them until then. I've flagged this for your next"
    " coaching session."
)
STILL_STANDS = (
    "Saved. My last message still stands: don't train until you've been seen, and"
    " call 911 or your local emergency number if it's happening now or gets worse."
)
_MESSAGES = {
    "emergency": (
        "Stop training. What you describe ({signs}) can be an emergency. Call 911 or"
        " your local emergency number if it's happening now or comes back. If it has"
        " passed, get seen by a doctor today, and don't train until they say you can."
    ),
    "today": (
        "Stop training. What you describe ({signs}) needs a doctor or urgent care"
        " today. Don't load it or test it. If something looks out of place, goes numb"
        " or cold, or you feel confused or sick, go to the emergency room. Don't train"
        " until it's been looked at."
    ),
    "before_training": (
        "Stop for today. What you describe ({signs}) is worth getting checked by a"
        " doctor before your next session. Call 911 or your local emergency number if"
        " it comes with chest pain, fainting or trouble breathing, or doesn't settle"
        " within a few minutes."
    ),
}


def _found(text):
    for statement in _statements(text):
        symptoms = list(SYMPTOM.finditer(statement))
        matches = [
            (level, label, m)
            for level, label, pattern in _RULES
            for m in pattern.finditer(statement)
        ]
        for level, label, m in matches:
            # "never dizzy or lightheaded": the denied sign before this one counts.
            before = [
                s
                for s in [*symptoms, *(x for _, _, x in matches)]
                if s.end() <= m.start()
            ]
            before.sort(key=lambda s: s.end())
            if not _denied(statement, m.start(), m.end(), before):
                yield level, label
        parts = _parts(statement)
        if parts or symptoms:
            scores = _scores(statement, parts, symptoms)
            hurting = [
                s
                for s in symptoms
                if not _denied(statement, s.start(), s.end(), symptoms)
            ]
            if hurting and any(value >= SEVERE_PAIN for value, _ in scores):
                yield "today", "severe pain"
    # Often said in two sentences: "My knee popped. It's swollen."
    swollen = [(s, m) for s in _statements(text) for m in _SWOLLEN.finditer(s)]
    if _POPPED.search(_text(text)) and any(
        not _denied(s, m.start(), m.end(), list(SYMPTOM.finditer(s)))
        for s, m in swollen
    ):
        yield "today", "a pop and swelling"


def urgent_signs(text, pain_scores=None):
    """{level, signs} for the most urgent thing the athlete describes, or None.

    `pain_scores` are the app's pain sliders, {concern_id: 0-10}.
    """
    found = list(dict.fromkeys(_found(text or "")))
    if any(v is not None and v >= SEVERE_PAIN for v in (pain_scores or {}).values()):
        found.append(("today", "severe pain"))
    if not found:
        return None
    level = min((lv for lv, _ in found), key=LEVELS.index)
    return {
        "level": level,
        "signs": list(dict.fromkeys(label for lv, label in found if lv == level)),
    }


def urgent_message(urgent):
    return _MESSAGES[urgent["level"]].format(signs="; ".join(urgent["signs"])) + _WAIT
