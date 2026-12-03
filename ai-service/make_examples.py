"""Request and response examples for app/openapi.json, made by the service itself.

Each example request is sent through the real endpoint, with the model
replaced by a fixed reply, so every response example is exactly what the code
returns for that reply: citations placed from the LMS's locators, figures
traced to their ids, the ratio computed here. An example written by hand
drifts from the code; one made here cannot, and tests/test_openapi_examples.py
fails if the file and this script disagree.

    python make_examples.py          # rewrite the examples in app/openapi.json
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

OPENAPI = Path(__file__).parent / "app" / "openapi.json"
KEY = "example-key"
MODEL = "gpt-4o-mini"

# --------------------------------------------------------------------------
# Lesson material: one manual page, one slide, one stretch of a video
# --------------------------------------------------------------------------

MANUAL = ("ก่อนเริ่มสอบ ผู้สอบต้องแสดงบัตรประจำตัวต่อกล้องให้เห็นชื่อและรูปชัดเจน "
          "จากนั้นกดปุ่มยืนยันตัวตน ระบบจะเทียบใบหน้ากับภาพที่ลงทะเบียนไว้ "
          "หากไม่ผ่านสามารถลองใหม่ได้ 2 ครั้ง")
SLIDE = ("ระหว่างสอบห้ามออกจากหน้าจอสอบ หากสลับหน้าต่างเกิน 3 ครั้ง "
         "ระบบจะแจ้งผู้คุมสอบ")
VIDEO = ("ถ้ากล้องไม่พบใบหน้าต่อเนื่องนาน 90 วินาที การสอบจะถูกหยุดชั่วคราว "
         "และผู้คุมสอบจะติดต่อกลับ")


def sources() -> list[dict]:
    return [
        {"source_id": "doc-778", "title": "คู่มือการสอบออนไลน์",
         "locator": {"type": "page", "page": 4}, "truncated": False, "text": MANUAL},
        {"source_id": "ppt-031", "title": "สไลด์ปฐมนิเทศผู้สอบ",
         "locator": {"type": "slide", "slide": 7}, "truncated": False, "text": SLIDE},
        {"source_id": "vid-219", "title": "วิดีโอแนะนำการสอบ",
         "locator": {"type": "time", "start_seconds": 95, "end_seconds": 160},
         "truncated": True, "text": VIDEO},
    ]


def lesson(task: str, **extra) -> dict:
    body = {"contract": "2.0", "task": task, "language": "th",
            "user_ref": "lms-user-1042", "course_ref": "SAFE-101", "sources": sources()}
    body.update(extra)
    return body


C_ID = {"ref": 1, "source_id": "doc-778", "quote": "ผู้สอบต้องแสดงบัตรประจำตัวต่อกล้อง"}
C_FACE = {"ref": 2, "source_id": "doc-778", "quote": "ระบบจะเทียบใบหน้ากับภาพที่ลงทะเบียนไว้"}
C_TABS = {"ref": 3, "source_id": "ppt-031", "quote": "หากสลับหน้าต่างเกิน 3 ครั้ง ระบบจะแจ้งผู้คุมสอบ"}
C_CAM = {"ref": 4, "source_id": "vid-219",
         "quote": "ถ้ากล้องไม่พบใบหน้าต่อเนื่องนาน 90 วินาที การสอบจะถูกหยุดชั่วคราว"}

LESSON = {
    "qa": (
        "Question answered from the material",
        lesson("qa", question="ขั้นตอนการยืนยันตัวตนก่อนสอบมีอะไรบ้าง"),
        {"status": "answered",
         "answer": "ผู้สอบต้องแสดงบัตรประจำตัวต่อกล้อง [1] แล้วระบบจะเทียบใบหน้ากับภาพที่"
                   "ลงทะเบียนไว้ [2] ระหว่างสอบหากกล้องไม่พบใบหน้านาน 90 วินาที "
                   "การสอบจะถูกหยุดชั่วคราว [4]",
         "citations": [C_ID, C_FACE, C_CAM]},
    ),
    "qa_insufficient": (
        "The material does not hold the answer: status insufficient, still HTTP 200",
        lesson("qa", question="ค่าธรรมเนียมการสอบเท่าไร"),
        {"status": "insufficient", "answer": "", "missing": "ค่าธรรมเนียมการสอบ"},
    ),
    "qa_english": (
        "Asked in English about Thai material",
        lesson("qa", language="auto", question="What happens if I switch windows during the exam?"),
        {"status": "answered",
         "answer": "If you switch windows more than 3 times, the system alerts the proctor [3].",
         "citations": [C_TABS]},
    ),
    "summary": (
        "Summary of the lesson",
        lesson("summary"),
        {"status": "answered",
         "answer": "ก่อนสอบต้องแสดงบัตรประจำตัว [1] และผ่านการเทียบใบหน้า [2] "
                   "ระหว่างสอบห้ามสลับหน้าต่างเกิน 3 ครั้ง [3] "
                   "และต้องอยู่หน้ากล้องตลอด หากไม่พบใบหน้า 90 วินาทีการสอบจะหยุด [4]",
         "citations": [C_ID, C_FACE, C_TABS, C_CAM]},
    ),
    "review_set": (
        "Review set: points, questions and answers",
        lesson("review_set", options={"max_items": 2}),
        {"status": "answered", "answer": "ทบทวนกติกาก่อนและระหว่างสอบ",
         "items": [
             {"point": "ต้องแสดงบัตรก่อนสอบ", "question": "ก่อนเริ่มสอบต้องแสดงอะไรต่อกล้อง",
              "answer": "บัตรประจำตัว", "refs": [1]},
             {"point": "การสลับหน้าต่างถูกนับ", "question": "สลับหน้าต่างเกินกี่ครั้งระบบจะแจ้งผู้คุมสอบ",
              "answer": "เกิน 3 ครั้ง", "refs": [3]}],
         "citations": [C_ID, C_TABS]},
    ),
    "practice_questions": (
        "Practice questions, multiple choice and short answer",
        lesson("practice_questions", options={"max_items": 2, "question_style": "mixed"}),
        {"status": "answered", "answer": "",
         "items": [
             {"style": "multiple_choice",
              "question": "ถ้ากล้องไม่พบใบหน้าต่อเนื่องนานเท่าไร การสอบจะถูกหยุดชั่วคราว",
              "choices": ["30 วินาที", "90 วินาที", "5 นาที"], "answer_index": 1,
              "explanation": "วิดีโอแนะนำระบุ 90 วินาที", "refs": [4]},
             {"style": "short_answer", "question": "ระบบเทียบใบหน้าผู้สอบกับอะไร",
              "answer": "ภาพที่ลงทะเบียนไว้", "explanation": "ตามคู่มือการสอบ", "refs": [2]}],
         "citations": [C_FACE, C_CAM]},
    ),
    "lesson_plan": (
        "Draft lesson plan within the minutes given",
        lesson("lesson_plan", question="ปฐมนิเทศผู้สอบใหม่", options={"duration_minutes": 45}),
        {"status": "answered", "answer": "แผนปฐมนิเทศเรื่องกติกาการสอบออนไลน์",
         "items": {
             "objectives": [{"text": "ผู้เรียนอธิบายขั้นตอนยืนยันตัวตนก่อนสอบได้", "refs": [1, 2]},
                            {"text": "ผู้เรียนบอกพฤติกรรมที่ระบบแจ้งผู้คุมสอบได้", "refs": [3, 4]}],
             "activities": [
                 {"title": "บรรยายขั้นตอนก่อนสอบ", "minutes": 15,
                  "description": "อธิบายการแสดงบัตรและการเทียบใบหน้า", "refs": [1, 2]},
                 {"title": "สาธิตระหว่างสอบ", "minutes": 20,
                  "description": "สาธิตการสลับหน้าต่างและการออกนอกกล้อง", "refs": [3, 4]},
                 {"title": "ถามตอบ", "minutes": 10, "description": "ตอบข้อสงสัย", "refs": [1]}],
             "assessment": [{"text": "ให้ผู้เรียนเรียงขั้นตอนก่อนสอบ", "refs": [1, 2]}]},
         "citations": [C_ID, C_FACE, C_TABS, C_CAM]},
    ),
}

# --------------------------------------------------------------------------
# Statistics: one quarter of one department
# --------------------------------------------------------------------------


def statistics(task: str, **extra) -> dict:
    body = {
        "contract": "2.0", "task": task, "language": "th", "user_ref": "hr-manager-7",
        "scope": {"label": "ฝ่ายปฏิบัติการ", "ref": "dept-ops"},
        "period": {"from": "2026-07-01", "to": "2026-09-30", "label": "ไตรมาส 3"},
        "metrics": [
            {"metric_id": "enrolled", "label": "จำนวนลงทะเบียน", "value": 420, "unit": "คน",
             "definition": "ผู้ใช้ที่ลงทะเบียนอย่างน้อยหนึ่งคอร์สในช่วงเวลา"},
            {"metric_id": "completed", "label": "จำนวนเรียนจบ", "value": 301, "unit": "คน",
             "definition": "ผู้ใช้ที่เรียนจบทุกคอร์สที่ลงทะเบียน"},
            {"metric_id": "overdue", "label": "คอร์สเลยกำหนด", "value": 37, "unit": "คอร์ส-ผู้ใช้",
             "definition": "การลงทะเบียนที่ผ่านกำหนดและยังไม่จบ"},
        ],
        "ratios": [{"ratio_id": "completion_rate", "label": "อัตราเรียนจบ",
                    "numerator": "completed", "denominator": "enrolled"}],
        "series": [{"series_id": "monthly_completed", "label": "เรียนจบรายเดือน", "unit": "คน",
                    "points": [{"period": "2026-07", "value": 88},
                               {"period": "2026-08", "value": 102},
                               {"period": "2026-09", "value": 111}]}],
        "skill_gaps": [{"skill_id": "sk-12", "skill": "ความปลอดภัยงานไฟฟ้า",
                        "required_level": 3, "current_level": 2,
                        "level_scale": "1-4 ตามกรอบสมรรถนะ",
                        "people_below": 64, "people_assessed": 160}],
    }
    body.update(extra)
    return body


ANALYTICS = {
    "report": (
        "Quarterly report; every figure traced to the ids it came from",
        statistics("report"),
        {"status": "answered", "sections": [
            {"heading": "ภาพรวม", "refs": ["enrolled", "completed", "completion_rate"],
             "text": "ไตรมาส 3 มีผู้ลงทะเบียน 420 คน เรียนจบ 301 คน คิดเป็น 71.7%"},
            {"heading": "แนวโน้ม", "refs": ["monthly_completed"],
             "text": "ผู้เรียนจบรายเดือนเพิ่มจาก 88 คนในเดือนกรกฎาคมเป็น 111 คนในเดือนกันยายน"},
            {"heading": "ช่องว่างทักษะ", "refs": ["sk-12"],
             "text": "ความปลอดภัยงานไฟฟ้า ระดับปัจจุบัน 2 ต่ำกว่าระดับที่ต้องการ 3 "
                     "ผู้ต่ำกว่าเกณฑ์ 64 จาก 160 คนที่ประเมิน"}]},
    ),
    "watchlist": (
        "What to keep an eye on",
        statistics("watchlist"),
        {"status": "answered", "sections": [
            {"heading": "คอร์สเลยกำหนด", "refs": ["overdue"],
             "text": "มีการลงทะเบียนที่เลยกำหนดและยังไม่จบ 37 รายการ ควรติดตามกับหัวหน้างาน"},
            {"heading": "ความปลอดภัยงานไฟฟ้า", "refs": ["sk-12"],
             "text": "ผู้ต่ำกว่าเกณฑ์ 64 คน เป็นทักษะด้านความปลอดภัยจึงควรติดตามก่อน"}]},
    ),
    "answer_insufficient": (
        "A question the statistics cannot answer: status insufficient, still HTTP 200",
        statistics("answer", question="ค่าใช้จ่ายการอบรมต่อคนเท่าไร"),
        {"status": "insufficient", "missing": "ข้อมูลค่าใช้จ่ายการอบรม"},
    ),
}

def run(path: str, request: dict, reply: dict | None, request_id: str, status: int = 200) -> dict:
    """POST the request through the real endpoint, the model replaced by reply."""
    from fastapi.testclient import TestClient

    from app import config, llm
    from app.main import app, limiter

    saved = config.API_KEY, llm.ask
    config.API_KEY = KEY
    llm.ask = lambda *a, **k: (json.dumps(reply, ensure_ascii=False), MODEL)
    limiter.reset()
    try:
        response = TestClient(app).post(path, json=request,
                                        headers={"X-Proctor-Key": KEY, "X-Request-Id": request_id})
    finally:
        config.API_KEY, llm.ask = saved
        limiter.reset()
    assert response.status_code == status, (path, request_id, response.text)
    return response.json()


def examples() -> dict:
    """{path: {"request": {...}, "response": {...}}} in OpenAPI Example objects."""
    out = {}
    for path, cases in (("/v2/lesson/tasks", LESSON), ("/v2/analytics/report", ANALYTICS)):
        requests, responses = {}, {}
        for name, (summary, request, reply) in cases.items():
            response = run(path, copy.deepcopy(request), reply, f"lms-{name.replace('_', '-')}")
            requests[name] = {"summary": summary, "value": request}
            responses[name] = {"summary": summary, "value": response}
        out[path] = {"request": requests, "response": responses}
    # An error, as the service words it: a page number that cannot be a page.
    bad = lesson("qa", question="ขั้นตอนการยืนยันตัวตนก่อนสอบมีอะไรบ้าง")
    bad["sources"][0]["locator"]["page"] = 0
    out["error"] = run("/v2/lesson/tasks", bad, None, "lms-7f3a", 422)
    return out


def apply(document: dict) -> dict:
    made_all = examples()
    error = made_all.pop("error")
    for path, made in made_all.items():
        operation = document["paths"][path]["post"]
        body = operation["requestBody"]["content"]["application/json"]
        body.pop("example", None)
        body["examples"] = made["request"]
        operation["responses"]["200"]["content"]["application/json"]["examples"] = made["response"]
    document["components"]["responses"]["Error"]["content"]["application/json"]["example"] = error
    return document


if __name__ == "__main__":
    document = apply(json.loads(OPENAPI.read_text(encoding="utf-8")))
    OPENAPI.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"wrote {sum(len(c) for c in (LESSON, ANALYTICS))} examples to {OPENAPI}")
