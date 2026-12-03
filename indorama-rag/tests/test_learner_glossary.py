"""A Thai question reaching an English catalogue.

The customer's catalogue of 1,830 courses has no Thai title at all. Before the
glossary, "มีหลักสูตรเรื่องความปลอดภัยไหม" was answered "not found" while 24
courses had Safety in the name, and "อยากเรียนภาวะผู้นำ" was refused as off
topic.
"""
import copy
import json

import pytest

from app import learner_glossary, learner_scope
from ingest import learner as build_learner

from test_learner import EXPORT


def _course(number, title, description):
    return {"id": number, "alias": f"course-{number}", "duration_minutes": 60,
            "detail_url": f"https://example.test/learning/detail/{number}",
            "enrollment": {"mandatory": False, "self_enrollment": True},
            "learning_outcomes": "[]", "skills_summary": "[]",
            "translations": [{"language": "english", "title": title,
                              "description": description}],
            "tags": [], "resources": []}


ENGLISH = copy.deepcopy(EXPORT)
ENGLISH["statistics"] = {"courses": 4}
ENGLISH["courses"] = [
    _course(11, "Workplace Safety", "Hazards at work and how to report them"),
    _course(12, "Safety Foundations Course", "The basics of a safe site"),
    _course(13, "Servant Leadership", "Leading by serving the team"),
    _course(14, "Oral Communication", "Speaking clearly to an audience"),
]


@pytest.fixture
def index(tmp_path):
    source = tmp_path / "export.json"
    source.write_text(json.dumps(ENGLISH, ensure_ascii=False), encoding="utf-8")
    path = tmp_path / "learner.sqlite"
    build_learner.build(str(source), str(path), str(tmp_path / "report.json"))
    from app import store as store_mod
    store = store_mod.Store(str(path))
    yield store
    store.close()


@pytest.fixture
def corpus(index):
    return learner_scope.corpus_text(index)


@pytest.fixture
def client(index, monkeypatch):
    from fastapi.testclient import TestClient

    from app import auth, config as config_mod, llm, main

    # The allowance is per caller and outlives a test; the file before this
    # one may have spent it.
    auth._buckets.clear()
    monkeypatch.setattr(config_mod, "LEARNER_INDEX_PATH", index.path)
    monkeypatch.setattr(main, "_learner", None)
    monkeypatch.setattr(main, "_learner_corpus", "")
    monkeypatch.setattr(config_mod, "API_KEYS", {})
    monkeypatch.setattr(llm, "ask", lambda system, user, timeout=None: ("คำตอบ", "m"))
    return TestClient(main.app)


def test_a_thai_topic_finds_the_english_courses_first(client):
    body = client.post("/learner/ask",
                       json={"question": "มีหลักสูตรเรื่องความปลอดภัยไหม"}).json()
    assert body["ok"] is True
    # Both safety courses, ahead of the Thai pages that share "หลักสูตร".
    assert body["sources"][:2] == ["course-11", "course-12"] \
        or body["sources"][:2] == ["course-12", "course-11"]


@pytest.mark.parametrize("question, course", [
    ("อยากเรียนภาวะผู้นำ", "course-13"),
    ("มีคอร์สการสื่อสารไหม", "course-14"),
])
def test_a_thai_topic_alone_gets_through_the_gate(client, question, course):
    """Neither question shares seven characters with an English catalogue;
    both were refused as off topic before."""
    response = client.post("/learner/ask", json={"question": question})
    assert response.status_code == 200
    assert response.json()["sources"][0] == course


def test_a_topic_the_catalogue_does_not_have_does_not_open_the_gate(corpus):
    # "บัญชี" is in the glossary; this catalogue has no accounting course.
    assessment = learner_scope.assess("อยากเรียนบัญชี", corpus)
    assert not assessment.in_scope
    assert assessment.anchors == []


@pytest.mark.parametrize("question", [
    "เมืองหลวงของฝรั่งเศสคืออะไร",
    "วันนี้อากาศเป็นยังไง",
])
def test_off_topic_is_still_refused_on_an_english_catalogue(client, question):
    response = client.post("/learner/ask", json={"question": question})
    assert response.status_code == 400
    assert response.json()["code"] == "off_topic"


def test_an_english_question_is_unchanged(client):
    body = client.post("/learner/ask",
                       json={"question": "Is there a Workplace Safety course?"}).json()
    assert body["sources"][0] == "course-11"


def test_a_longer_term_hides_the_shorter_one_inside_it():
    # ข้อมูลส่วนบุคคล is privacy, not "data".
    assert learner_glossary.terms_in("หลักสูตรข้อมูลส่วนบุคคล") == ["ข้อมูลส่วนบุคคล"]
    assert "data" not in learner_glossary.anchors("หลักสูตรข้อมูลส่วนบุคคล")


def test_every_stem_is_long_enough_for_a_trigram_index():
    short = [(th, s) for th, stems in learner_glossary.GLOSSARY.items()
             for s in stems if len(s) < 3]
    assert not short
