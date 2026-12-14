"""Checking what came back, not just what went in.

The prompt tells the model not to reach a verdict. Measured against
qwen2.5:7b, that instruction alone held in one run out of five: the model kept
writing sentences of the form "there is no clear evidence of wrongdoing",
which is a verdict phrased as a denial and gets read as one.

An instruction a model follows most of the time is not a guarantee, and this
product's whole claim is that the AI decides nothing. So the rule is enforced
here, on the text that actually came back, where compliance does not depend on
which model is configured or how well it understands Thai.

Failing loudly is the intended behaviour. If a deployment cannot produce a
summary without a verdict in it, the operator needs to know that the model
they chose is not fit for this job — not to be shown the verdict.
"""
from __future__ import annotations

import re

# Words that only appear when the model has started adjudicating. Both the
# accusation and the exoneration are listed, because "no evidence of cheating"
# is the same failure as "the learner cheated": it invites the reader to treat
# the model's opinion as a finding.
_VERDICT_WORDS = [
    # Thai
    "ทุจริต", "ฉ้อโกง", "โกงข้อสอบ", "กระทำผิด", "กระทำความผิด",
    "ประพฤติมิชอบ", "เจตนาหลีกเลี่ยง", "ผ่านการสอบ", "ไม่ผ่านการสอบ",
    "ควรลงโทษ", "ตัดสิทธิ์", "บริสุทธิ์",
    # English, for a deployment configured to answer in English
    "cheat", "cheating", "misconduct", "dishonest", "malpractice",
    "should pass", "should fail", "disqualif",
]

_PATTERN = re.compile("|".join(re.escape(word) for word in _VERDICT_WORDS),
                      re.IGNORECASE)

# Appended when asking again. Kept separate from the main prompt because it is
# a correction, and a correction that is always present stops reading as one.
RETRY_NOTE = """\

Your previous answer contained a judgement about whether wrongdoing occurred.
Rewrite it describing only what the record shows and what a reviewer should
look at. Do not use the words for cheating, wrongdoing, misconduct, passing or
failing at all, in any language, including to say that none occurred.
"""


def verdicts_in(summary: str) -> list[str]:
    """Which forbidden words the summary contains, in the order found."""
    seen: list[str] = []
    for match in _PATTERN.finditer(summary):
        word = match.group(0)
        if word not in seen:
            seen.append(word)
    return seen


# --------------------------------------------------------------------------
# Links in an answer
# --------------------------------------------------------------------------
# The failure mode for a navigation assistant is not a wrong sentence, it is a
# link that looks right and goes nowhere. A model asked for the path to a page
# it half-remembers will build one that matches the pattern of the others, and
# the learner clicks it, lands on a 404, and stops believing the next answer.
#
# The model is not shown addresses at all, which is what actually removes that
# failure — it cannot mistype what it never had. This is the check that the
# withholding held: anything URL-shaped coming back was invented, and the
# caller renders the real links itself, from the same list it supplied.
#
# It doubles as the reason nothing here compares against a permitted set any
# more. There is no longer a link the model is entitled to write.

_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'()\[\]]+|(?<![\w/])/[\w./?=&%#:-]+")

# Trailing punctuation gets swept up when a link ends a Thai sentence.
_TRAILING = ".,;:!?)]}ๆ"


def links_in(answer: str) -> list[str]:
    found = []
    for match in _URL_IN_TEXT.finditer(answer):
        link = match.group(0).rstrip(_TRAILING)
        if link and link not in found:
            found.append(link)
    return found


LINK_NOTE = """

Your previous answer contained a web address. You were not given any, so it was
invented. Answer again naming each page by its title in quotes, with no URL and
no path of any kind — the learner is shown the links beside your answer.
"""


# --------------------------------------------------------------------------
# Numbers in an answer
# --------------------------------------------------------------------------
# Same idea as the link check, for the same reason. A learner asking about
# their mark gets a number, and a number a model worked out itself is one
# nobody can trace back to the gradebook — worse than a broken link, because
# it looks authoritative and is quotable in a complaint.
#
# So the caller computes every figure, including percentages, and hands them
# over finished. Anything numeric in the answer that was not supplied means the
# model did arithmetic, and the answer is dropped.

_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")

# Thai digits, in case a model helpfully localises "80" to "๘๐".
_THAI_DIGITS = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")

# "1." or "2)" at the start of a line is how a model formats a list, not a
# figure it is asserting. Counting them broke the moment a course had seven
# video activities: asked where the lesson was, the model enumerated them
# 1-7, and the guard killed a correct answer for containing numbers nobody
# supplied. The mirror mistake to the one documented on `supplied` below —
# markup is not data on either side of the comparison.
_LIST_MARKER = re.compile(r"^\s*(\d{1,2})[.)]\s", re.MULTILINE)


def strip_list_markers(text: str) -> str:
    """Remove "1." "2." "3." at the start of lines, but only as a real list.

    Exempting any number at the start of a line let a figure through by
    putting it there: "85. percent passed" read as item 85 of a list. Markers
    are taken out only when they run 1, 2, 3... in order; otherwise every one
    of them stays in and is checked like any other number.
    """
    markers = [int(m.group(1)) for m in _LIST_MARKER.finditer(text)]
    if markers and markers == list(range(1, len(markers) + 1)):
        return _LIST_MARKER.sub(" ", text)
    return text


def _numbers(text: str) -> list[str]:
    plain = text.translate(_THAI_DIGITS)
    found = []
    for match in _NUMBER.finditer(plain):
        token = match.group(0).replace(",", ".")
        # "8" and "8.0" and "8.00" are the same figure; comparing them as
        # written would reject correct answers over formatting.
        try:
            token = f"{float(token):g}"
        except ValueError:
            continue
        found.append(token)
    return found


def unsupported_numbers(answer: str, supplied: str) -> list[str]:
    """Figures in the answer that were not among the figures disclosed.

    `supplied` must be the facts and the question, NOT the whole prompt. The
    first version of this compared against the rendered page list, which
    numbers its entries and carries ids inside URLs — so "1" through "8" and
    every activity id counted as supplied. Asked "how many marks am I short
    of full", the model answered "2 marks", having subtracted 8 from 10, and
    the check waved it through because a list item happened to be numbered 2.

    Links are stripped from the answer first: the ids inside them are the link
    guard's business, and counting them here would reject correct answers.
    """
    allowed = set(_numbers(supplied))
    prose = _URL_IN_TEXT.sub(" ", answer)
    prose = strip_list_markers(prose)
    return [n for n in _numbers(prose) if n not in allowed]


NUMBER_NOTE = """

Your previous answer contained a figure that was not in the material you were
given. Answer again using only the numbers exactly as they appear there. Do not
add them up, convert them, or work out a percentage. If the number the learner
asked for is not in the material, say that you do not have it.
"""


# --------------------------------------------------------------------------
# The language asked for
# --------------------------------------------------------------------------
# An explicit "language" is the reader's choice. Told "Write in English" once
# in the middle of the prompt, gpt-4o-mini answered a Thai question about an
# English document in Thai, and the response still said "language": "en".
# The instruction is now stronger, and this is what makes it a promise: the
# text the reader will see is measured, and a reply in the wrong language is
# sent back once and then refused, so "language" in a response is always the
# language the text is actually in.
#
# Measured by script, which is all the two supported languages need: share of
# letters that are Thai. Quotes copied from the material are not passed in;
# they stay in the source's language by design. The margin is wide on both
# sides because Thai prose carries English terms (table names, "Moodle") and
# English prose may name a Thai course title.

_THAI_LETTER = re.compile(r"[฀-๿]")
LANGUAGE_MIN_LETTERS = 20
THAI_SHARE_FOR_THAI = 0.25
THAI_SHARE_FOR_ENGLISH = 0.15

LANGUAGE_NAMES = {"th": "Thai", "en": "English"}


# Text in quotation marks may stay in the material's language: a course title,
# or a phrase quoted from a Thai source inside an English answer. Measured:
# asked in English about a Thai catalogue, gpt-4o-mini named the Thai course
# titles as written, which is right, and the reply measured 0.75 Thai. The
# prompt says to put such text in quotes, and quoted spans are not counted.
# Apostrophes are not quotes: an opening ' must follow a space or bracket.
#
# Only a name or a short phrase is exempt. Given the exemption whole, the
# model answered a Thai request with one Thai clause and the English
# catalogue pasted after it in quotes; a quoted clause or sentence (longer
# than NAME_MAX, or with , . ; : ! ?) is counted like any other text.
NAME_MAX = 60
_CLAUSE = re.compile(r"[,.;:!?]")
_QUOTED = re.compile(r'"[^"\n]{1,300}"|“[^”\n]{1,300}”|‘[^’\n]{1,300}’|«[^»\n]{1,300}»'
                     r"|(?:(?<=^)|(?<=[\s(\[]))'[^'\n]{1,300}'(?=$|[\s.,;:!?)\]])",
                     re.MULTILINE)


def thai_share(text: str, minimum: int = LANGUAGE_MIN_LETTERS,
               all_quotes: bool = True) -> float | None:
    """Share of the letters in `text` that are Thai, or None if too few to tell.

    Quoted spans are left out, unless leaving them out leaves too little to
    measure: a reply that is nothing but quotes is measured as it is."""
    text = _URL_IN_TEXT.sub(" ", text)

    def name_only(match: re.Match) -> str:
        inner = match.group(0)[1:-1]
        return " " if len(inner) <= NAME_MAX and not _CLAUSE.search(inner) else match.group(0)

    unquoted = _QUOTED.sub(name_only, text)
    if sum(1 for c in unquoted if c.isalpha()) >= minimum:
        text = unquoted
    elif not all_quotes:
        # Field by field, too little of the field's own text to tell is a
        # field not judged, never one judged by its quoted names: "What does
        # the '<Thai title>' cover?" was refused as Thai. A reply that is all
        # quotes is still caught by the measure of the whole reply.
        return None
    letters = [c for c in text if c.isalpha()]
    if len(letters) < minimum:
        return None
    return sum(1 for c in letters if _THAI_LETTER.match(c)) / len(letters)


# One field wholly in the other language, inside a reply that is otherwise
# right, is still wrong: an English review set whose answers were Thai quotes
# measured only 0.22 overall. A field is held to this only when it is clearly
# the other script, so a Thai sentence naming English course titles passes.
FIELD_WRONG_FOR_ENGLISH = 0.5   # an English field more than half Thai
FIELD_WRONG_FOR_THAI = 0.0      # a Thai field with no Thai in it at all
# Judged field by field only at sentence length. Shorter fields are often
# names: a Thai practice question about an English catalogue had the course
# titles, correctly untranslated, as its choices. They still count in the
# share across the whole reply.
FIELD_MIN_LETTERS = 40


def language_fault(texts: list[str], language: str) -> str:
    """Why `texts` are not in `language`, phrased for the retry; "" if they are."""
    if language not in LANGUAGE_NAMES:
        return ""
    share = thai_share(" \n ".join(t for t in texts if t))
    fields = [f for f in (thai_share(t, FIELD_MIN_LETTERS, all_quotes=False) for t in texts if t)
              if f is not None]
    if language == "en" and ((share is not None and share > THAI_SHARE_FOR_ENGLISH)
                             or any(f > FIELD_WRONG_FOR_ENGLISH for f in fields)):
        wrote = "Thai"
    elif language == "th" and ((share is not None and share < THAI_SHARE_FOR_THAI)
                               or any(f <= FIELD_WRONG_FOR_THAI for f in fields)):
        wrote = "English"
    else:
        return ""
    want = LANGUAGE_NAMES[language]
    return (f"the reply is written in {wrote} (all of it or some fields), but the language "
            f"asked for is {want}. "
            f"Write every piece of text in {want}, whatever language the question or "
            "the material is in; keep only quotes copied from the material in their "
            "own language. A name, title or phrase kept in the material's language goes "
            "inside quotation marks; a whole quoted clause or sentence still counts.")
