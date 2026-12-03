"""Thai topic words, and the English a catalogue writes them in.

Added when a customer replaced the catalogue with an export whose 1,830 course
titles are all English. The gate and the search in app.learner_scope work on
characters the question shares with the catalogue, and a Thai question shares
none with an English title: "มีหลักสูตรเรื่องความปลอดภัยไหม" came back "not
found" while 24 courses had Safety in the name.

So a Thai topic word also searches for its English. Each entry is a word a
learner types and the stems a course title uses for it — stems, because the
index is trigrams and "manag" finds Management, Manager and Managing alike.
Every stem is at least three characters: a trigram index cannot match less.

Like app.lexicon, the list is meant to be read and extended. A topic missing
from it is a Thai question that finds nothing in an English catalogue, which
is a visible failure somebody can report; adding the word is the fix.
"""

from __future__ import annotations

# Thai, as a learner writes it -> English stems as course titles write them.
# Longer Thai phrases first where one contains another, so the specific one
# is what gets reported (see terms_in).
GLOSSARY: dict[str, tuple[str, ...]] = {
    # ---- safety, health, environment ----
    "ความปลอดภัยไซเบอร์": ("cyber",),
    "ความปลอดภัย": ("safety",),
    "ปลอดภัย": ("safety",),
    "อาชีวอนามัย": ("occupational", "safety"),
    "สุขภาพ": ("health", "wellness", "wellbeing"),
    "ปฐมพยาบาล": ("first aid",),
    "ดับเพลิง": ("fire",),
    "อัคคีภัย": ("fire",),
    "ไฟไหม้": ("fire",),
    "สารเคมี": ("chemical", "hazard"),
    "อันตราย": ("hazard",),
    "สิ่งแวดล้อม": ("environment",),
    "ความยั่งยืน": ("sustainab", "esg"),
    "ไฟฟ้า": ("electric",),
    "ความเครียด": ("stress",),

    # ---- leading and managing ----
    "ภาวะผู้นำ": ("leader",),
    "ผู้นำ": ("leader",),
    "การบริหาร": ("manag",),
    "การจัดการ": ("manag",),
    "ผู้จัดการ": ("manag",),
    "หัวหน้างาน": ("supervis", "leader"),
    "บริหารโครงการ": ("project",),
    "โครงการ": ("project",),
    "บริหารเวลา": ("time manag",),
    "การโค้ช": ("coach",),
    "โค้ช": ("coach",),
    "การตัดสินใจ": ("decision",),
    "การแก้ปัญหา": ("problem",),
    "กลยุทธ์": ("strateg",),
    "ความเสี่ยง": ("risk",),
    "การเปลี่ยนแปลง": ("change",),

    # ---- people and working together ----
    "การสื่อสาร": ("communicat",),
    "สื่อสาร": ("communicat",),
    "การนำเสนอ": ("presentation",),
    "การเจรจา": ("negotiat",),
    "การทำงานเป็นทีม": ("team",),
    "ทีม": ("team",),
    "ทรัพยากรบุคคล": ("human resource",),
    "ความหลากหลาย": ("diversity", "inclusion"),
    "บริการลูกค้า": ("customer service",),
    "ลูกค้า": ("customer",),
    "ความคิดสร้างสรรค์": ("creativ",),
    "นวัตกรรม": ("innovat",),
    "จริยธรรม": ("ethic",),

    # ---- business functions ----
    "การเงิน": ("financ",),
    "บัญชี": ("accounting",),
    "การตลาด": ("marketing",),
    "การขาย": ("sales", "selling"),
    "จัดซื้อ": ("procurement", "purchas"),
    "ห่วงโซ่อุปทาน": ("supply chain",),
    "โลจิสติกส์": ("logistic",),
    "การผลิต": ("production", "manufactur"),
    "บำรุงรักษา": ("maintenance",),
    "คุณภาพ": ("quality",),
    "ตรวจสอบ": ("audit",),
    "กฎหมาย": ("law", "legal"),
    "การปฏิบัติตามกฎ": ("compliance",),

    # ---- digital and data ----
    "ดิจิทัล": ("digital",),
    "คอมพิวเตอร์": ("computer",),
    "ข้อมูลส่วนบุคคล": ("privacy", "pdpa"),
    "การวิเคราะห์ข้อมูล": ("analytic", "data"),
    "ข้อมูล": ("data",),
    "ปัญญาประดิษฐ์": ("artificial intelligence",),
    "เอไอ": ("artificial intelligence",),
    "ไซเบอร์": ("cyber",),
    "เขียนโปรแกรม": ("programming", "python"),
    "เอ็กเซล": ("excel",),

    # ---- language ----
    "ภาษาอังกฤษ": ("english",),
}

# The shortest Thai entry that is allowed to match. Below this a word turns up
# inside unrelated ones; ทีม is the shortest above and is kept on purpose.
_MIN_THAI = 3


def terms_in(question: str) -> list[str]:
    """The glossary's Thai words found in the question, longest first, with
    any word that is part of a longer one already found left out.

    :param question: as typed
    """
    found: list[str] = []
    for word in sorted(GLOSSARY, key=len, reverse=True):
        if len(word) >= _MIN_THAI and word in question \
                and not any(word in longer for longer in found):
            found.append(word)
    return found


def anchors(question: str) -> list[str]:
    """English stems to search for, from the Thai topic words in the question.

    :param question: as typed
    :return: distinct stems, in the order their Thai words were found
    """
    out: list[str] = []
    for word in terms_in(question):
        for stem in GLOSSARY[word]:
            if stem not in out:
                out.append(stem)
    return out
