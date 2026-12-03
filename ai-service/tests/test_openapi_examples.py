"""The examples in app/openapi.json are what the service returns.

make_examples.py sends each example request through the real endpoint with a
fixed model reply. If the code changes what it returns, or someone edits an
example by hand, the file and the code disagree and this fails: run
`python make_examples.py` and read the diff before committing it.
"""
import copy
import json

import make_examples


def test_the_examples_in_the_api_description_are_what_the_service_returns():
    document = json.loads(make_examples.OPENAPI.read_text(encoding="utf-8"))
    assert make_examples.apply(copy.deepcopy(document)) == document


def test_every_task_has_an_example():
    tasks = {request[1]["task"] for request in make_examples.LESSON.values()}
    assert tasks == {"qa", "summary", "review_set", "practice_questions", "lesson_plan"}
    statuses = {reply["status"] for _, _, reply in make_examples.ANALYTICS.values()}
    assert statuses == {"answered", "insufficient"}
