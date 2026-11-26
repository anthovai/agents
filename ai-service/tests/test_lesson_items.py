"""Contract 2.0, phase 2: review sets, practice questions, lesson plans, and
the rate limit. Same scripted model as test_lesson.py."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import config, llm
from app.main import app, limiter

from test_lesson import KEY, Script, a_request

CITES = [{"ref": 1, "source_id": "doc-778", "quote": "ผู้สอบต้องแสดงบัตรประจำตัวต่อกล้อง"},
         {"ref": 2, "source_id": "vid-219", "quote": "ระบบจะเทียบใบหน้ากับภาพที่ลงทะเบียนไว้"}]


@pytest.fixture(autouse=True)
def keyed(monkeypatch):
    monkeypatch.setattr(config, "API_KEY", KEY)
    limiter.reset()


@pytest.fixture
def client():
    return TestClient(app, headers={"X-Proctor-Key": KEY})


@pytest.fixture
def model(monkeypatch):
    def install(*replies):
        script = Script(*replies)
        monkeypatch.setattr(llm, "ask", script)
        return script
    return install


def post(client, **change):
    return client.post("/v2/lesson/tasks", json=a_request(**change))


def copy(value):
    return json.loads(json.dumps(value, ensure_ascii=False))


# --------------------------------------------------------------------------
# Review set
# --------------------------------------------------------------------------

REVIEW = {"status": "answered", "answer": "ทบทวนก่อนสอบ",
          "items": [{"point": "ต้องแสดงบัตรก่อนสอบ", "question": "ก่อนสอบต้องแสดงอะไร",
                     "answer": "บัตรประจำตัว", "refs": [1]},
                    {"point": "ระบบเทียบใบหน้า", "question": "ระบบเทียบใบหน้ากับอะไร",
                     "answer": "ภาพที่ลงทะเบียนไว้", "refs": [2]}],
          "citations": CITES}


def test_a_review_set_comes_back_item_by_item(client, model):
    script = model(REVIEW)
    reply = post(client, task="review_set", question="").json()
    assert reply["status"] == "answered" and len(reply["items"]) == 2
    assert reply["items"][0]["refs"] == [1]
    assert [c["locator"]["type"] for c in reply["citations"]] == ["page", "time"]
    assert "review set" in script.calls[0]["system"]
    assert "NUMBER OF ITEMS: at most 5" in script.calls[0]["user"]


def test_every_item_must_rest_on_a_citation(client, model):
    bare = copy(REVIEW)
    del bare["items"][1]["refs"]
    model(bare, bare)
    response = post(client, task="review_set")
    assert response.status_code == 502
    assert "item 2 needs refs" in response.json()["error"]["message"]


def test_an_item_citing_nothing_that_exists_is_refused(client, model):
    wrong = copy(REVIEW)
    wrong["items"][0]["refs"] = [7]
    model(wrong, wrong)
    assert post(client, task="review_set").status_code == 502


def test_more_items_than_asked_for_is_refused(client, model):
    many = copy(REVIEW)
    model(many, many)
    assert post(client, task="review_set", options={"max_items": 1}).status_code == 502


def test_a_citation_no_item_uses_is_not_returned(client, model):
    spare = copy(REVIEW)
    spare["items"] = spare["items"][:1]
    model(spare)
    reply = post(client, task="review_set").json()
    assert [c["ref"] for c in reply["citations"]] == [1]
    # The truncated video was not used, so it is not reported as used.
    assert reply["used_truncated_sources"] == []


# --------------------------------------------------------------------------
# Practice questions
# --------------------------------------------------------------------------

MC = {"style": "multiple_choice", "question": "ก่อนสอบต้องแสดงอะไรต่อกล้อง",
      "choices": ["บัตรประจำตัว", "ใบเสร็จ", "หนังสือเรียน"], "answer_index": 0,
      "explanation": "คู่มือกำหนดให้แสดงบัตรประจำตัว", "refs": [1]}
SHORT = {"style": "short_answer", "question": "ระบบเทียบใบหน้ากับอะไร",
         "answer": "ภาพที่ลงทะเบียนไว้", "explanation": "ตามวิดีโอ", "refs": [2]}
PRACTICE = {"status": "answered", "answer": "", "items": [MC, SHORT], "citations": CITES}


def test_practice_questions_of_both_styles(client, model):
    model(PRACTICE)
    reply = post(client, task="practice_questions").json()
    assert reply["items"][0]["answer_index"] == 0 and reply["items"][1]["answer"]
    assert reply["answer"] == ""


@pytest.mark.parametrize("change, fault", [
    ({"answer_index": 3}, "answer_index"),
    ({"choices": ["บัตรประจำตัว", "บัตรประจำตัว", "ใบเสร็จ"]}, "the same"),
    ({"choices": ["บัตรประจำตัว", "ใบเสร็จ"]}, "3 to 5 choices"),
    ({"style": "essay"}, "style"),
    ({"explanation": ""}, "explanation"),
])
def test_a_malformed_question_is_refused(client, model, change, fault):
    bad = {"status": "answered", "items": [dict(MC, **change)], "citations": CITES}
    model(bad, bad)
    response = post(client, task="practice_questions")
    assert response.status_code == 502
    assert fault in response.json()["error"]["message"]


def test_only_the_style_asked_for(client, model):
    model(PRACTICE, PRACTICE)
    response = post(client, task="practice_questions",
                    options={"question_style": "multiple_choice"})
    assert response.status_code == 502
    assert "style must be one of multiple_choice" in response.json()["error"]["message"]


def test_the_correct_choice_must_use_the_materials_figures(client, model):
    # The manual says 2 attempts; a "correct" answer of 5 is the model's own.
    made_up = copy(PRACTICE)
    made_up["items"][0]["choices"] = ["สอบได้ 5 ครั้ง", "สอบได้ 2 ครั้ง", "ไม่จำกัด"]
    model(made_up, made_up)
    response = post(client, task="practice_questions")
    assert response.status_code == 502
    assert "figures" in response.json()["error"]["message"]


def test_a_wrong_choice_may_carry_a_wrong_figure(client, model):
    # Measured shape: "1 ครั้ง" and "3 ครั้ง" beside the right "2 ครั้ง".
    distracting = copy(PRACTICE)
    distracting["items"][0]["choices"] = ["สอบได้ 2 ครั้ง", "สอบได้ 1 ครั้ง", "สอบได้ 7 ครั้ง"]
    model(distracting)
    assert post(client, task="practice_questions").json()["status"] == "answered"


def test_a_wrong_choice_still_may_not_carry_a_link(client, model):
    linking = copy(PRACTICE)
    linking["items"][0]["choices"] = ["บัตรประจำตัว", "ดู https://evil.example", "ใบเสร็จ"]
    model(linking, linking)
    assert post(client, task="practice_questions").status_code == 502


def test_the_same_ref_twice_for_one_source_is_one_citation(client, model):
    doubled = copy(REVIEW)
    doubled["citations"].append({"ref": 1, "source_id": "doc-778",
                                 "quote": "ก่อนเริ่มสอบ ผู้สอบต้องแสดงบัตรประจำตัวต่อกล้อง"})
    model(doubled)
    reply = post(client, task="review_set").json()
    assert [c["ref"] for c in reply["citations"]] == [1, 2]


def test_the_same_ref_for_two_sources_is_refused(client, model):
    ambiguous = copy(REVIEW)
    ambiguous["citations"].append({"ref": 1, "source_id": "vid-219",
                                   "quote": "ระบบจะเทียบใบหน้ากับภาพที่ลงทะเบียนไว้"})
    model(ambiguous, ambiguous)
    assert post(client, task="review_set").status_code == 502


def test_a_figure_from_the_material_is_a_fine_choice(client, model):
    fine = copy(PRACTICE)
    fine["items"][0]["choices"] = ["สอบได้ 2 ครั้ง", "สอบได้ไม่จำกัด", "สอบได้ครั้งเดียว"]
    model(fine)
    assert post(client, task="practice_questions").json()["status"] == "answered"


# --------------------------------------------------------------------------
# Lesson plan
# --------------------------------------------------------------------------

PLAN = {"status": "answered", "answer": "แผนการสอนเรื่องการยืนยันตัวตน",
        "items": {"objectives": [{"text": "อธิบายขั้นตอนก่อนสอบได้", "refs": [1]}],
                  "activities": [{"title": "บรรยาย", "minutes": 20,
                                  "description": "อธิบายการแสดงบัตร", "refs": [1]},
                                 {"title": "สาธิต", "minutes": 25,
                                  "description": "สาธิตการเทียบใบหน้า", "refs": [2]}],
                  "assessment": [{"text": "ถามตอบขั้นตอน", "refs": [1, 2]}]},
        "citations": CITES}


def test_a_lesson_plan_within_its_length(client, model):
    script = model(PLAN)
    reply = post(client, task="lesson_plan", options={"duration_minutes": 50}).json()
    assert reply["status"] == "answered"
    assert [a["minutes"] for a in reply["items"]["activities"]] == [20, 25]
    assert "LESSON LENGTH: 50 minutes" in script.calls[0]["user"]


def test_minutes_are_not_mistaken_for_invented_figures(client, model):
    # 20 and 25 are nowhere in the material, and that is correct for a plan.
    model(PLAN)
    assert post(client, task="lesson_plan").status_code == 200


def test_a_plan_longer_than_the_lesson_is_refused(client, model):
    model(PLAN, PLAN)
    response = post(client, task="lesson_plan", options={"duration_minutes": 30})
    assert response.status_code == 502
    assert "45 minutes" in response.json()["error"]["message"]


def test_a_plan_without_assessment_is_refused(client, model):
    partial = copy(PLAN)
    del partial["items"]["assessment"]
    model(partial, partial)
    assert post(client, task="lesson_plan").status_code == 502


# --------------------------------------------------------------------------
# Options, and not enough material
# --------------------------------------------------------------------------

@pytest.mark.parametrize("task, options, path", [
    ("qa", {"duration_minutes": 30}, "options.duration_minutes"),
    ("review_set", {"question_style": "mixed"}, "options.question_style"),
    ("lesson_plan", {"duration_minutes": 5}, "options.duration_minutes"),
    ("practice_questions", {"max_items": 50}, "options.max_items"),
])
def test_an_option_that_does_not_belong_is_named(client, task, options, path):
    response = post(client, task=task, options=options)
    assert response.status_code == 422
    assert response.json()["error"]["message"].startswith(path)


def test_not_enough_material_for_questions_is_an_answer(client, model):
    model({"status": "insufficient", "answer": "", "missing": "เนื้อหาไม่พอสำหรับออกข้อสอบ"})
    reply = post(client, task="practice_questions").json()
    assert reply["status"] == "insufficient" and reply["items"] == []


# --------------------------------------------------------------------------
# Rate limit
# --------------------------------------------------------------------------

def test_more_than_the_minute_allows_is_refused_with_a_wait(client, model, monkeypatch):
    monkeypatch.setattr(config, "RATE_PER_MINUTE", 3)
    model({"status": "insufficient", "answer": "x"}, {"status": "insufficient", "answer": "x"},
          {"status": "insufficient", "answer": "x"})
    for _ in range(3):
        assert post(client).status_code == 200
    refused = post(client)
    assert refused.status_code == 429
    assert refused.json()["error"]["code"] == "rate_limited"
    assert int(refused.headers["Retry-After"]) >= 1


def test_too_many_at_once_is_refused(client, monkeypatch):
    monkeypatch.setattr(config, "MAX_CONCURRENT", 1)
    assert limiter.admit() == 0  # one request in flight
    response = post(client)
    assert response.status_code == 429
    limiter.release()


def test_a_refused_request_does_not_count_against_the_minute(client, model, monkeypatch):
    monkeypatch.setattr(config, "RATE_PER_MINUTE", 2)
    model({"status": "insufficient", "answer": "x"})
    assert client.post("/v2/lesson/tasks", json={"contract": "1.0"}).status_code == 400
    assert post(client).status_code == 200


def test_reading_the_description_is_not_rate_limited(client, monkeypatch):
    monkeypatch.setattr(config, "RATE_PER_MINUTE", 0)
    assert client.get("/v2/openapi.json").status_code == 200
