"""The AI reviewer, as a service.

It drafts a summary of one monitored sitting for whoever has to review a
hundred of them, and proof-reads Thai questions imported from a PDF. It never
sees a face, a clip, a score or a name — see contract.py, which enforces that
rather than asking for it.

Deliberately stateless: nothing is written down here. The calling platform
already holds the record, and a second copy of learner activity on our
infrastructure would be a data-protection liability we have no use for.
"""
from __future__ import annotations

import json
import logging
import pathlib
import re
import time
import uuid

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse

from . import analytics, config, contract, guard, lesson, llm, prompts

log = logging.getLogger("ai.lesson")
# Its own handler: uvicorn configures only its own loggers, and without this
# the audit line went nowhere outside the tests.
if not log.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    log.addHandler(_handler)
    log.setLevel(logging.INFO)

# Thai labels for the learner's own record.
#
# The model copies what it is shown, so what it is shown has to be a phrase a
# learner would recognise. Field names in an answer are a schema leaking
# through the product.
FACT_LABELS = {
    "opens": "เปิดให้สอบ",
    "closes": "ปิดรับ",
    "timelimitminutes": "เวลาทำข้อสอบ (นาที)",
    "attemptsallowed": "จำนวนครั้งที่สอบได้",
    "attemptsused": "สอบไปแล้ว (ครั้ง)",
    "grade": "คะแนนที่ได้",
    "gradeoutof": "คะแนนเต็ม",
    "gradepercent": "คิดเป็นร้อยละ",
    "passmark": "เกณฑ์ผ่าน",
    "passed": "ผลการตัดสิน",
    "notattempted": "สถานะ",
}

# What each kind of page is, in the language of the answer. Same reasoning as
# the fact labels: whatever the model is handed, it copies.
KIND_LABELS = {
    "course": "รายวิชา",
    "section": "หัวข้อในรายวิชา",
    "activity": "กิจกรรม",
    "page": "หน้าเนื้อหา",
    "quiz": "ข้อสอบ",
    "lesson": "บทเรียน",
    "video": "วิดีโอ",
    "resource": "ไฟล์ประกอบการเรียน",
    "tool": "เครื่องมือ",
}

# Booleans read as prose or they read as "True", which is neither Thai nor an
# answer. Written out here so the model has the finished words to copy.
FACT_BOOLEANS = {
    "passed": {True: "ผ่านเกณฑ์", False: "ยังไม่ผ่านเกณฑ์"},
    "notattempted": {True: "ยังไม่ได้ทำข้อสอบนี้", False: ""},
}

# FastAPI's own /docs, /redoc and /openapi.json are switched off: they were
# served to anyone who could reach the port, key or no key, and described the
# bodies only as "object" anyway. The contract 2.0 description is a written
# document, served behind the key at /v2/openapi.json.
app = FastAPI(title="KAISER Proctor AI reviewer", version=config.SERVICE_VERSION,
              docs_url=None, redoc_url=None, openapi_url=None)

OPENAPI = pathlib.Path(__file__).with_name("openapi.json")


def require_key(x_proctor_key: str = Header(default="")) -> None:
    if config.API_KEY and x_proctor_key != config.API_KEY:
        raise HTTPException(status_code=401, detail="bad key")


def _failed(code: str, message: str, status: int = 502) -> JSONResponse:
    return JSONResponse(status_code=status,
                        content={"ok": False, "error": {"code": code, "message": message}})


@app.get("/health")
def health() -> dict:
    ok, problem = llm.reachable()
    return {
        "ok": True,
        "service": "ai-reviewer",
        "version": config.SERVICE_VERSION,
        "contract": config.CONTRACT_VERSION,
        "models": {
            "summarise": config.MODEL_SUMMARISE,
            "ask": config.MODEL_ASK,
            "questions": config.MODEL_QUESTIONS,
        },
        "model": config.LLM_MODEL,
        # Which host is answering, so an operator can see at a glance whether
        # this deployment is sending anything off the premises.
        "backend": config.LLM_BASE_URL,
        "backend_reachable": ok,
        "backend_problem": problem,
    }


@app.get("/prompts")
def get_prompts() -> dict:
    """The instructions the model is given, verbatim.

    Exposed because they are part of what is being sold: a customer's auditor
    can read the guardrails without being given the source, and our tests can
    assert on them from outside the process.
    """
    return {"ok": True, "contract": config.CONTRACT_VERSION, "prompts": prompts.ALL}


@app.post("/summarise", dependencies=[Depends(require_key)], response_model=None)
def summarise(body: dict) -> JSONResponse | dict:
    if body.get("contract") not in config.SUPPORTED_CONTRACTS:
        return _failed("contract_mismatch",
                       f"this service speaks contract {config.CONTRACT_VERSION}", 400)

    try:
        facts = contract.sitting(body.get("sitting"))
    except contract.ContractError as error:
        return _failed("invalid_payload", str(error), 422)

    material = "บันทึกการเรียน 1 ครั้ง:\n" + json.dumps(
        facts, ensure_ascii=False, indent=2)

    spend = llm.budget()

    try:
        content, model = llm.ask(prompts.SUMMARISE, material, config.MODEL_SUMMARISE,
                                 spend.remaining())
        # Ask once more if it reached a verdict; small models do this often
        # enough that one retry is worth the wait, and rare enough that the
        # wait is usually not incurred. The retry comes out of the same budget,
        # so the request as a whole still finishes inside AI_TIMEOUT.
        verdicts = guard.verdicts_in(content)
        if verdicts and spend.enough_for_another():
            content, model = llm.ask(prompts.SUMMARISE + guard.RETRY_NOTE, material,
                                     config.MODEL_SUMMARISE, spend.remaining())
            verdicts = guard.verdicts_in(content)
    except llm.LlmError as error:
        return _failed(error.code, error.message)

    if verdicts:
        # Nothing improper is shown to a reviewer. An operator whose model
        # cannot manage this needs to know it is unfit for the job, and the
        # word it used is the fastest way to see why.
        return _failed("guardrail_violation",
                       "the model reached a verdict: " + ", ".join(verdicts), 502)

    return {
        "ok": True,
        "summary": content,
        "model": model,
        "contract": config.CONTRACT_VERSION,
        # Echoed back so a reviewer looking at a stored summary can tell what
        # it was actually written from, months later.
        "reviewed": facts,
    }


@app.post("/ask", dependencies=[Depends(require_key)], response_model=None)
def ask(body: dict) -> JSONResponse | dict:
    """Answer a learner's question about finding their way around the site.

    The retrieval happens on the calling platform, because it is the only side
    that knows what this learner is allowed to open. If it found nothing it
    must not call here at all — an assistant that answers from general
    knowledge when the site has no matching page is worse than one that says
    it does not know, and refusing here is the second line, not the first.
    """
    if body.get("contract") not in config.SUPPORTED_CONTRACTS:
        return _failed("contract_mismatch",
                       f"this service speaks contract {config.CONTRACT_VERSION}", 400)

    try:
        # The version marker is envelope, not payload — the other endpoints
        # never see it because theirs is nested one level down.
        asked = contract.ask({k: v for k, v in body.items() if k != "contract"})
    except contract.ContractError as error:
        return _failed("invalid_payload", str(error), 422)

    if not asked["context"]:
        return _failed("no_context",
                       "no pages were supplied, so there is nothing to answer from", 422)

    def describe(index: int, item: dict) -> str:
        # No URL, deliberately.
        #
        # The interface renders the pages as links beside the answer, so a URL
        # written into the prose is a second copy of something the learner can
        # already click — and it was arriving as a wall of
        # "http://host/mod/kaivideo/view.php?id=177" in the middle of a Thai
        # sentence. Withholding it also retires the failure the link guard
        # exists for: a model that was never shown a URL cannot mistype one.
        #
        # The kind is labelled rather than bracketed for the same reason the
        # facts below are: "[video]" gets copied into the reply verbatim, and
        # a learner should not have to read our field names.
        lines = [f"{index + 1}. {item['title']}"]
        if item["kind"]:
            lines.append(f"   {KIND_LABELS.get(item['kind'], item['kind'])}")
        if item["summary"]:
            lines.append(f"   {item['summary']}")
        # The learner's own record, one fact per line and already finished —
        # every percentage was computed by the caller, so the model has no
        # reason to do arithmetic and no excuse for having done any.
        #
        # Labelled in the language of the answer rather than by field name:
        # a model handed "gradeoutof: 10" copies that string into its reply,
        # and a learner should not have to read our schema.
        for key, fact in (item.get("facts") or {}).items():
            if isinstance(fact, bool):
                fact = FACT_BOOLEANS[key][fact]
            lines.append(f"   {FACT_LABELS.get(key, key)}: {fact}")
        return "\n".join(lines)

    pages = "\n".join(describe(n, item) for n, item in enumerate(asked["context"]))
    material = f"คำถามของผู้เรียน:\n{asked['question']}\n\nหน้าที่ผู้เรียนเปิดได้:\n{pages}"

    # What the model may put a number to: the figures it was handed, plus any
    # the learner typed themselves. Deliberately not the rendered page list —
    # that is numbered, and its links carry ids, and both would license
    # arithmetic by accident.
    disclosed = " ".join(
        [asked["question"]]
        + [f"{fact}" for item in asked["context"]
           for fact in (item.get("facts") or {}).values()]
    )

    spend = llm.budget()

    try:
        content, model = llm.ask(prompts.ASK, material, config.MODEL_ASK,
                                 spend.remaining())

        # One retry, and the note names the fault so the second attempt is
        # aimed at it rather than being the same request again. It spends what
        # is left of the budget, not a fresh one: two full timeouts would put
        # the request past Moodle's outer limit and lose the diagnosis.
        if spend.enough_for_another():
            if guard.links_in(content):
                content, model = llm.ask(prompts.ASK + guard.LINK_NOTE, material,
                                         config.MODEL_ASK, spend.remaining())
            elif guard.unsupported_numbers(content, disclosed):
                content, model = llm.ask(prompts.ASK + guard.NUMBER_NOTE, material,
                                         config.MODEL_ASK, spend.remaining())
    except llm.LlmError as error:
        return _failed(error.code, error.message)

    made_up = guard.unsupported_numbers(content, disclosed)
    if made_up:
        # A figure the model worked out itself cannot be traced to the
        # gradebook, and a learner will quote it in a complaint. Dropping the
        # answer is the cheaper outcome.
        return _failed("unsupported_number",
                       "the model produced figures it was not given: "
                       + ", ".join(made_up), 502)

    invented = guard.links_in(content)
    if invented:
        # Every link is an invented one now: the model is shown page titles and
        # no addresses at all, so anything URL-shaped in the reply was built
        # from a guess. It used to be enough to check the link was one we
        # offered, back when we offered them — a link that looks right and goes
        # nowhere is the failure that costs the feature its credibility, and
        # the surest way to avoid it is to never put the model in a position to
        # write one.
        return _failed("invented_link",
                       "the model produced links, which it was not given: "
                       + ", ".join(invented), 502)

    return {
        "ok": True,
        "answer": content,
        "model": model,
        "contract": config.CONTRACT_VERSION,
        # Which pages the answer was allowed to draw on, so the caller can show
        # them alongside and a learner is never relying on prose alone.
        "sources": asked["context"],
    }


@app.post("/check-questions", dependencies=[Depends(require_key)], response_model=None)
def check_questions(body: dict) -> JSONResponse | dict:
    if body.get("contract") not in config.SUPPORTED_CONTRACTS:
        return _failed("contract_mismatch",
                       f"this service speaks contract {config.CONTRACT_VERSION}", 400)

    try:
        items = contract.questions(body.get("questions"))
    except contract.ContractError as error:
        return _failed("invalid_payload", str(error), 422)

    try:
        content, model = llm.ask(
            prompts.CHECK_QUESTIONS,
            json.dumps(items, ensure_ascii=False, indent=2),
            config.MODEL_QUESTIONS)
    except llm.LlmError as error:
        return _failed(error.code, error.message)

    findings = [
        finding for finding in llm.extract_json_array(content)
        if isinstance(finding, dict) and finding.get("id")
    ]

    return {
        "ok": True,
        "findings": findings,
        "model": model,
        "contract": config.CONTRACT_VERSION,
    }


# ==========================================================================
# Contract 2.0
# ==========================================================================
# Called from an LMS's backend, never from a browser. Unlike contract 1.x, the
# key is not optional here: an empty AI_API_KEY used to mean "no check at all",
# which is a fine default for a container only Moodle can reach and the wrong
# one for an API another company's servers call. With no key configured these
# endpoints answer "unavailable" rather than open.

_REQUEST_ID = re.compile(r"^[A-Za-z0-9._:-]{1,100}$")


def _request_id(request: Request) -> str:
    given = request.headers.get("x-request-id", "")
    return given if _REQUEST_ID.fullmatch(given) else uuid.uuid4().hex


def _v2_failed(code: str, message: str, status: int, request_id: str) -> JSONResponse:
    # Every refusal is logged with the id the caller was given, so an LMS
    # team quoting it can be answered; before this, only requests that
    # reached the model had a line. The code and status only, never the
    # message: an invalid_payload message names the caller's fields.
    log.info("refused request=%s code=%s status=%d", request_id, code, status)
    return JSONResponse(status_code=status, headers={"X-Request-Id": request_id},
                        content={"ok": False, "error": {"code": code, "message": message},
                                 "request_id": request_id})


@app.middleware("http")
async def v2_envelope(request: Request, call_next):
    """Key and size, before a contract 2.0 body is read at all."""
    if not request.url.path.startswith("/v2/"):
        return await call_next(request)
    request_id = _request_id(request)
    if not config.API_KEY:
        return _v2_failed("unavailable", "this service has no API key configured", 503,
                          request_id)
    if request.headers.get("x-proctor-key", "") != config.API_KEY:
        return _v2_failed("unauthorized", "missing or wrong X-Proctor-Key", 401, request_id)
    try:
        length = int(request.headers.get("content-length") or 0)
    except ValueError:
        length = 0
    if length > config.MAX_BODY_BYTES:
        return _v2_failed("payload_too_large",
                          f"the request body is over {config.MAX_BODY_BYTES} bytes", 413,
                          request_id)
    request.state.request_id = request_id
    if request.method != "POST":
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        return response

    wait = limiter.admit()
    if wait:
        failed = _v2_failed("rate_limited",
                            f"more than {config.RATE_PER_MINUTE} requests a minute or "
                            f"{config.MAX_CONCURRENT} at once", 429, request_id)
        failed.headers["Retry-After"] = str(wait)
        return failed
    try:
        response = await call_next(request)
    finally:
        limiter.release()
    response.headers["X-Request-Id"] = request_id
    return response


class Limiter:
    """Requests a minute and requests at once, for the one key there is.

    A sliding minute rather than a fixed one, so a burst at 59 seconds and
    another at 61 cannot pass twice the limit. Every model call costs money and
    takes a slot the provider limits too; this is what keeps one integration
    with a loop in it from spending both.
    """

    def __init__(self) -> None:
        import threading
        self._lock = threading.Lock()
        self._times: list[float] = []
        self._running = 0

    def admit(self) -> int:
        """0 if admitted, else the seconds to wait before trying again."""
        now = time.monotonic()
        with self._lock:
            self._times = [t for t in self._times if t > now - 60]
            if len(self._times) >= config.RATE_PER_MINUTE:
                return max(1, int(self._times[0] + 60 - now) + 1)
            if self._running >= config.MAX_CONCURRENT:
                return 5
            self._times.append(now)
            self._running += 1
            return 0

    def release(self) -> None:
        with self._lock:
            self._running = max(0, self._running - 1)

    def reset(self) -> None:
        with self._lock:
            self._times, self._running = [], 0


limiter = Limiter()


@app.get("/v2/openapi.json")
def openapi_document() -> JSONResponse:
    return JSONResponse(json.loads(OPENAPI.read_text(encoding="utf-8")))


# What an LLM failure means to the caller. A model that did not answer is
# "try again"; a model that answered badly is "this did not work".
_LLM_FAILURES = {"timeout": ("timeout", 504), "unreachable": ("unavailable", 503)}
_LLM_MESSAGES = {
    "timeout": "the model did not answer in time",
    "unavailable": "the model is not available at the moment",
    "generation_failed": "the model could not produce an answer",
}

_MARKERS = re.compile(r"\[\d{1,2}\]")

# Credential-shaped text a provider may echo back in an error ("invalid api key
# sk-..."). The message is worth logging for diagnosis; the key in it is not.
_SECRETS = re.compile(
    r"(?i)(sk|pk|rk|ak)-[A-Za-z0-9_-]{6,}"
    r"|bearer\s+[A-Za-z0-9._~+/=-]+"
    r"|(api[_-]?key|token|secret|password)\s*[:=]\s*\S+"
    r"|\?[^\s]*=[^\s]*"
    r"|[A-Za-z0-9_-]{32,}")


def _redact(text: str) -> str:
    return _SECRETS.sub("[redacted]", text).replace("\r", " ").replace("\n", " ")


@app.post("/v2/lesson/tasks", response_model=None)
async def lesson_task(request: Request) -> JSONResponse:
    request_id = request.state.request_id
    started = time.monotonic()

    # Counted as it arrives. The middleware's Content-Length check turns away
    # an honest oversized request early, but a chunked body has no length and
    # a header can understate one; this is the check that holds either way.
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > config.MAX_BODY_BYTES:
            return _v2_failed("payload_too_large",
                              f"the request body is over {config.MAX_BODY_BYTES} bytes", 413,
                              request_id)
    try:
        body = json.loads(raw)
    except ValueError:
        return _v2_failed("invalid_payload", "the body is not JSON", 422, request_id)
    if not isinstance(body, dict):
        return _v2_failed("invalid_payload", "the body must be an object", 422, request_id)
    if body.get("contract") != lesson.CONTRACT:
        return _v2_failed("contract_mismatch",
                          f"this endpoint speaks contract {lesson.CONTRACT}", 400, request_id)
    try:
        task = lesson.request({k: v for k, v in body.items() if k != "contract"})
    except lesson.TooLarge as error:
        return _v2_failed("payload_too_large", str(error), 413, request_id)
    except contract.ContractError as error:
        return _v2_failed("invalid_payload", str(error), 422, request_id)

    material, tag = lesson.material(task)
    system = prompts.LESSON_TASKS[task["task"]].format(
        tag=tag, language=prompts.LANGUAGE_NAMES[task["language"]])
    allowed = lesson.disclosed(task)
    material_links = set(guard.links_in(allowed))
    spend = llm.budget(config.LESSON_TIMEOUT[task["task"]])

    def audit(outcome: str) -> None:
        # Who and what, never the content: the material is the customer's, and
        # a log is a second copy nobody agreed to keep.
        log.info("lesson task=%s request=%s user=%s course=%s sources=%d chars=%d "
                 "outcome=%s seconds=%.1f", task["task"], request_id, task["user_ref"] or "-",
                 task["course_ref"] or "-", len(task["sources"]),
                 sum(len(s["text"]) for s in task["sources"]), outcome,
                 time.monotonic() - started)

    verified, fault, model, note = None, "", "", ""
    try:
        for _attempt in range(2):
            content, model = await anyio.to_thread.run_sync(
                lambda: llm.ask(system + note, material, config.MODEL_LESSON,
                                spend.remaining(), config.LESSON_MAX_TOKENS, json_mode=True))
            verified, fault = lesson.check(lesson.parse(content), task)
            if verified:
                # Every piece of text the model wrote that a user will read:
                # an answer, what is missing, each question, choice and
                # explanation, each activity.
                prose = _MARKERS.sub(" ", " \n ".join(verified["_prose"]))
                # Wrong choices of a question are checked for links only.
                everything = prose + " \n " + " \n ".join(verified.get("_distractors", []))
                figures = guard.unsupported_numbers(prose, allowed)
                # Exact links found in the material, not substrings of it.
                links = [link for link in guard.links_in(everything)
                         if link not in material_links]
                if figures:
                    verified, fault = None, ("the answer contains figures that are not in the "
                                             "material: " + ", ".join(figures) + ". Use only "
                                             "numbers exactly as they appear in the material; "
                                             "if you counted things, name them instead.")
                elif links:
                    verified, fault = None, ("the answer contains web addresses that are not "
                                             "in the material: " + ", ".join(links) + ".")
                else:
                    # Quotes are not in _prose: they stay in the source's
                    # language. Everything else the reader sees is measured.
                    fault = guard.language_fault(
                        verified["_prose"] + verified.get("_distractors", []), task["language"])
                    if fault:
                        verified = None
            if verified or not spend.enough_for_another():
                break
            note = ("\n\nYour previous reply was rejected because " + fault
                    + " Reply again with one corrected JSON object.")
    except llm.LlmError as error:
        code, status = _LLM_FAILURES.get(error.code, ("generation_failed", 502))
        if error.status == 404:
            code, status = "unavailable", 503  # the configured model is not installed
        # The provider's own message stays here. It names hosts, model names and
        # account details that are the operator's business, not the caller's;
        # the caller gets the code and the request id to quote to us.
        log.warning("lesson request=%s model failure %s status=%s: %r", request_id, error.code,
                    error.status, _redact(error.message)[:400])
        audit(code)
        return _v2_failed(code, _LLM_MESSAGES[code], status, request_id)

    if not verified:
        audit("generation_failed")
        return _v2_failed("generation_failed",
                          "the model's answer failed a check and was not returned: " + fault,
                          502, request_id)

    verified.pop("_prose", None)
    verified.pop("_distractors", None)
    audit(verified["status"])
    return JSONResponse(headers={"X-Request-Id": request_id}, content={
        "ok": True,
        "task": task["task"],
        "language": task["language"],
        **verified,
        "model": model,
        "contract": lesson.CONTRACT,
        "request_id": request_id,
    })


@app.post("/v2/analytics/report", response_model=None)
async def analytics_report(request: Request) -> JSONResponse:
    """A report, an answer, a watch list or recommendations from statistics.

    The same envelope as /v2/lesson/tasks: key, size and rate are checked by
    the middleware, the body is counted as it arrives, a reply that fails a
    check is sent back once with the fault named, and then refused.
    """
    request_id = request.state.request_id
    started = time.monotonic()

    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > config.MAX_BODY_BYTES:
            return _v2_failed("payload_too_large",
                              f"the request body is over {config.MAX_BODY_BYTES} bytes", 413,
                              request_id)
    try:
        body = json.loads(raw)
    except ValueError:
        return _v2_failed("invalid_payload", "the body is not JSON", 422, request_id)
    if not isinstance(body, dict):
        return _v2_failed("invalid_payload", "the body must be an object", 422, request_id)
    if body.get("contract") != analytics.CONTRACT:
        return _v2_failed("contract_mismatch",
                          f"this endpoint speaks contract {analytics.CONTRACT}", 400, request_id)
    try:
        task = analytics.request({k: v for k, v in body.items() if k != "contract"})
    except lesson.TooLarge as error:
        return _v2_failed("payload_too_large", str(error), 413, request_id)
    except contract.ContractError as error:
        return _v2_failed("invalid_payload", str(error), 422, request_id)

    material, tag = analytics.material(task)
    system = prompts.ANALYTICS_TASKS[task["task"]].format(
        tag=tag, language=prompts.LANGUAGE_NAMES[task["language"]])
    spend = llm.budget(config.TIMEOUT)

    def audit(outcome: str) -> None:
        log.info("analytics task=%s request=%s user=%s scope=%s metrics=%d series=%d skills=%d "
                 "outcome=%s seconds=%.1f", task["task"], request_id, task["user_ref"] or "-",
                 task["scope"]["ref"] or "-", len(task["metrics"]), len(task["series"]),
                 len(task["skill_gaps"]), outcome, time.monotonic() - started)

    verified, fault, model, note = None, "", "", ""
    try:
        for _attempt in range(2):
            content, model = await anyio.to_thread.run_sync(
                lambda: llm.ask(system + note, material, config.MODEL_LESSON,
                                spend.remaining(), config.LESSON_MAX_TOKENS, json_mode=True))
            verified, fault = analytics.check(analytics.parse(content), task)
            if verified or not spend.enough_for_another():
                break
            note = ("\n\nYour previous reply was rejected because " + fault
                    + " Reply again with one corrected JSON object.")
    except llm.LlmError as error:
        code, status = _LLM_FAILURES.get(error.code, ("generation_failed", 502))
        if error.status == 404:
            code, status = "unavailable", 503
        log.warning("analytics request=%s model failure %s status=%s: %r", request_id,
                    error.code, error.status, _redact(error.message)[:400])
        audit(code)
        return _v2_failed(code, _LLM_MESSAGES[code], status, request_id)

    if not verified:
        audit("generation_failed")
        return _v2_failed("generation_failed",
                          "the model's report failed a check and was not returned: " + fault,
                          502, request_id)

    audit(verified["status"])
    return JSONResponse(headers={"X-Request-Id": request_id}, content={
        "ok": True,
        "task": task["task"],
        "language": task["language"],
        "status": verified["status"],
        "sections": verified["sections"],
        # The figures this service worked out, with how, so a reader can check.
        "derived": task["derived"],
        **({"answer": verified["answer"], "missing": verified["missing"]}
           if verified["status"] == "insufficient" else {}),
        "model": model,
        "contract": analytics.CONTRACT,
        "request_id": request_id,
    })
