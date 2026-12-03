"""The service: a question in, an answer with its sources out.

Five properties are enforced here rather than asked for in the prompt, because
each is something a model will get right most of the time, and the times it
does not are the times that matter:

* **An off-topic question never reaches the model.** Decided by app.scope
  before retrieval runs. Measured: without it, five of six off-topic Thai
  questions retrieved material, and material is all it takes.
* **Nothing found means no model call either.** A model handed a question with
  no material will answer anyway, from whatever it learned about CodeIgniter
  applications elsewhere, and that answer describes a system that is not this
  one. Deciding it in code is cheaper and more certain than asking the model
  to decline.
* **The answer may only name what it was shown.** Not what exists in the
  corpus — what was in the material for this question. See guard.py.
* **The answer may not do arithmetic.** Every figure has to appear in the
  material or the question. Handed a list stating "26 ตาราง", a model copied
  the list out, recounted its own transcription, and reported 22.
* **The sources come back with the answer.** Not a citation the model wrote —
  the actual chunks that were put in front of it, so the reader can check the
  answer against the schema rather than against their memory of it.
"""

import hashlib
import json
import os
import threading

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from . import (agent, auth, config, guard, indexing, learner_prompts,
               learner_scope, llm, memory, prompts, scope, store as store_mod)

app = FastAPI(title="Indorama LMS system assistant", version="1.0.0")

_store: store_mod.Store | None = None
_vocabulary: set[str] = set()
_chats: memory.Store | None = None

# The learner catalogue, opened separately and never mixed with the one above.
# Its corpus text is held in memory because the scope gate tests every question
# against it — see app/learner_scope, which cannot use a vocabulary because
# Thai has no word boundaries to build one from.
_learner: store_mod.Store | None = None
_learner_corpus: str = ""
_learner_path: str = ""
_learner_lock = threading.Lock()


def _open_learner() -> store_mod.Store | None:
    """The learner index, or None when this deployment has not been given one.

    Absent rather than empty: a deployment that only answers developer
    questions should say the learner endpoints are not configured, not answer
    every catalogue question with "nothing matched" and leave somebody
    wondering which of the two it meant.

    Which file that is comes from :func:`app.indexing.active_path` and is
    compared on every call, because an upload replaces the catalogue by
    pointing at a different generation. Holding the first one opened forever
    was the earlier behaviour and it meant a customer who uploaded a new
    export saw no change until somebody restarted the container — the failure
    is silent, and it looks exactly like an upload that did not work.
    """
    global _learner, _learner_corpus, _learner_path
    if not config.LEARNER_INDEX_PATH:
        return None
    path = indexing.active_path()
    if not path or not os.path.exists(path):
        return None
    with _learner_lock:
        if _learner is None or _learner_path != path:
            store = store_mod.Store(path)
            # Built before either global is reassigned: a question arriving
            # mid-swap should see the old index with its own corpus, not the
            # new index with the old one's scope gate.
            corpus = learner_scope.corpus_text(store)
            _learner, _learner_corpus, _learner_path = store, corpus, path
        return _learner


def _memory() -> memory.Store:
    global _chats
    if _chats is None:
        _chats = memory.Store(config.CHAT_DIR)
    return _chats


def _open() -> store_mod.Store:
    global _store, _vocabulary
    if _store is None:
        _store = store_mod.Store(config.INDEX_PATH)
        _vocabulary = _store.vocabulary()
    return _store


def _failed(code: str, message: str, status: int) -> JSONResponse:
    """Every failure names itself.

    The caller gets a code it can branch on and a sentence a person can act on.
    An assistant that returns an empty answer when something went wrong is
    indistinguishable from one that had nothing to say.
    """
    return JSONResponse({"ok": False, "code": code, "detail": message},
                        status_code=status)


_PAGE = os.path.join(os.path.dirname(__file__), "static", "chat.html")


@app.get("/")
def page() -> FileResponse:
    """The chat page, served by the same process as the API.

    A separate front end would need its own server, its own build and its own
    CORS story, for a demo that runs on one laptop. One file, no build step,
    same origin — and it exists because ``curl`` on Windows mangles Thai on the
    way to the process, which makes the API unusable by hand in the language
    every question is asked in.
    """
    return FileResponse(_PAGE, media_type="text/html; charset=utf-8")


@app.get("/health")
def health() -> dict:
    if not os.path.exists(config.INDEX_PATH):
        return {"ok": False, "code": "no_index",
                "detail": f"no index at {config.INDEX_PATH}; run ingest.build"}
    store = _open()
    return {
        "ok": True,
        "chunks": store.count(),
        "vocabulary": len(_vocabulary),
        "model": config.LLM_MODEL,
        "build": store.meta(),
    }


@app.post("/search", response_model=None,
          dependencies=[Depends(auth.require_key)])
def search(body: dict) -> JSONResponse | dict:
    """Retrieval on its own, with no model involved.

    Kept as its own endpoint because it is how a retrieval complaint gets
    diagnosed. When an answer is wrong, the first question is whether the right
    chunk was even found, and that should not require running a model to learn.
    """
    question = (body.get("question") or "").strip()
    if not question:
        return _failed("empty_question", "no question was supplied", 422)
    store = _open()
    assessment = scope.assess(question, _vocabulary)
    hits = store.search(question, limit=body.get("limit", 8), assessment=assessment)
    # The scope decision is reported rather than only acted on. When a question
    # comes back empty the first thing worth knowing is whether it was refused
    # as off-topic or searched and not found, and those look identical from the
    # outside.
    return {"ok": True, "question": question,
            "in_scope": assessment.in_scope,
            "matched_terms": {"named": assessment.named,
                              "english": assessment.english,
                              "thai": assessment.thai},
            "kinds_searched": sorted(assessment.kinds),
            "hits": [{"chunk_id": h["chunk_id"], "kind": h["kind"],
                      "ref": h["ref"], "title": h["title"]} for h in hits]}


@app.post("/ask", response_model=None,
          dependencies=[Depends(auth.require_key_and_allowance)])
def ask(body: dict) -> JSONResponse | dict:
    question = (body.get("question") or "").strip()
    if not question:
        return _failed("empty_question", "no question was supplied", 422)

    store = _open()

    # Scope first, and a refusal here never reaches the model. An off-topic
    # question used to retrieve three tables anyway — Thai function words
    # collided with the Thai in our own labels — and a model handed material
    # answers from it. The two refusals are kept apart because they mean
    # different things to whoever reads them: one says this assistant is the
    # wrong place to ask, the other says it is the right place and the corpus
    # does not go that deep.
    assessment = scope.assess(question, _vocabulary)
    if not assessment.in_scope:
        return _failed("off_topic",
                       "this assistant only answers about the structure of the "
                       "Indorama LMS — its tables, routes and source files. The "
                       "question does not name anything in it.", 400)

    hits = store.search(question, limit=config.CONTEXT_CHUNKS, assessment=assessment)
    if not hits:
        return _failed("no_material",
                       "the question is about the system, but nothing in the "
                       f"indexed schema, routes or source structure matches "
                       f"[{assessment.why()}]", 404)

    material = "\n\n".join(
        f"--- {h['title']} ---\n{h['text']}" for h in hits)

    # Say when what was shown is a sample.
    #
    # This is the safety net under the digests, and it matters more than they
    # do. A digest exists for the sets that could be worked out in advance; this
    # covers every set that could not. Four correct table definitions handed to
    # a model that was asked "which tables" produces four correct table names
    # and no indication that there were twenty-two more — the answer is wrong
    # in the only way that survives being checked, because everything in it is
    # true.
    #
    # A digest already in the material means the complete list is present, so
    # the warning would contradict it.
    total = store.total_matches(assessment.named,
                                assessment.english + assessment.anchors,
                                assessment.kinds)
    has_digest = any(h["kind"] == "digest" for h in hits)
    if total > len(hits) and not has_digest:
        material += (
            f"\n\n--- ขอบเขตของข้อมูลข้างต้น ---\n"
            f"ข้อมูลที่ให้มาข้างบนมี {len(hits)} รายการ แต่ในระบบมีอีกรวม {total} รายการ "
            f"ที่ตรงกับคำถามนี้ — ที่แสดงคือ**ตัวอย่างที่ตรงที่สุด ไม่ใช่รายการครบ** "
            f"ถ้าคำถามขอรายการทั้งหมดหรือจำนวนรวม ต้องบอกผู้ถามว่านี่ไม่ใช่รายการครบ "
            f"และห้ามสรุปจำนวนรวมจากสิ่งที่เห็น")

    user = f"คำถาม:\n{question}\n\nข้อมูลจากระบบ:\n{material}"

    # Checked against what was shown, not against the whole corpus. A real
    # table name the model was never given did not come from the material.
    allowed = guard.allowed_from(hits)

    def ungrounded(answer: str) -> list[str]:
        return (guard.unknown_identifiers(answer, allowed)
                + guard.ungrounded_columns(answer, hits)
                + guard.unsupported_numbers(answer, material, question))

    budget = llm.Budget(config.TIMEOUT)
    try:
        content, model = llm.ask(prompts.ASK, user, budget.remaining())

        invented = ungrounded(content)
        if invented and budget.enough_for_another():
            note = guard.RETRY_NOTE.format(names=", ".join(invented))
            content, model = llm.ask(prompts.ASK + note, user, budget.remaining())
            invented = ungrounded(content)
    except llm.LlmError as exc:
        return _failed(exc.code, exc.message, 502)

    if invented:
        # Dropped rather than shown with a warning beside it. A reader who
        # wanted the answer will take the name anyway, and the whole cost of
        # this failure is that the name gets used.
        return _failed("ungrounded_answer",
                       "the model produced names or figures that were not in the "
                       "material it was given: " + ", ".join(invented), 502)

    return {
        "ok": True,
        "answer": content,
        "model": model,
        "sources": [{"chunk_id": h["chunk_id"], "kind": h["kind"],
                     "ref": h["ref"], "title": h["title"]} for h in hits],
        # Complete lists are returned whole, for the caller to render beside
        # the answer.
        #
        # The prompt asks the model not to transcribe them, and this is what
        # makes that instruction affordable rather than a loss of information.
        # Asked which tables hold sensitive data, qwen2.5:7b-instruct copied out
        # the 26-row list and wrote ``tbl_meetup`` — the real name is
        # ``tbl_meetings_zoom``. The guard caught it and the whole answer was
        # dropped, which is correct and useless: the list was right there in the
        # material, and the only thing that went wrong was asking a model to
        # retype it.
        "lists": [{"ref": h["ref"], "title": h["title"], "text": h["text"]}
                  for h in hits if h["kind"] == "digest"],
    }


# --------------------------------------------------------------------------
# The agent: a conversation, with tools
# --------------------------------------------------------------------------
#
# /ask above is kept rather than replaced. It is one question, one retrieval,
# no model discretion about what to look at — which makes it the thing to reach
# for when an agent answer is wrong and the question is whether retrieval or
# the agent loop is at fault.


@app.post("/chat", response_model=None,
          dependencies=[Depends(auth.require_key_and_allowance)])
def chat(body: dict) -> JSONResponse | dict:
    """One turn of a conversation. Starts one if no id is given."""
    user_id = (body.get("user_id") or "").strip()
    question = (body.get("message") or "").strip()
    if not user_id:
        return _failed("no_user", "user_id is required", 422)
    if not question:
        return _failed("empty_question", "no message was supplied", 422)

    store = _open()
    chats = _memory()

    try:
        conversation_id = body.get("conversation_id") or ""
        if conversation_id:
            turns = chats.turns(user_id, conversation_id)
        else:
            # Titled from the first question, trimmed. A list of conversations
            # all called "New chat" is a list nobody can navigate.
            title = question[:60] + ("…" if len(question) > 60 else "")
            conversation_id = chats.start(user_id, title)
            turns = []

        # The question is stored before the answer exists.
        #
        # If the model fails, the turn that caused it is still in the file. A
        # transcript that silently drops the questions that went wrong is the
        # transcript somebody is reading precisely because something went wrong.
        chats.append(user_id, conversation_id, "user", question)
    except memory.MemoryError_ as exc:
        return _failed(exc.code, exc.message,
                       413 if exc.code == "quota_exceeded" else 404)

    try:
        result = agent.answer(store, question, turns, _vocabulary)
    except agent.Refusal as exc:
        chats.append(user_id, conversation_id, "assistant",
                     f"[{exc.code}] {exc.message}")
        payload = {"ok": False, "code": exc.code, "detail": exc.message,
                   "conversation_id": conversation_id}
        return JSONResponse(payload, status_code=exc.status)
    except llm.LlmError as exc:
        chats.append(user_id, conversation_id, "assistant",
                     f"[{exc.code}] {exc.message}")
        payload = {"ok": False, "code": exc.code, "detail": exc.message,
                   "conversation_id": conversation_id}
        return JSONResponse(payload, status_code=502)

    note = ", ".join(result["sources"])
    chats.append(user_id, conversation_id, "assistant", result["answer"],
                 note=f"อ้างอิง: {note}" if note else "")

    return {"ok": True, "conversation_id": conversation_id, **result}


# --------------------------------------------------------------------------
# The learner assistant
# --------------------------------------------------------------------------
#
# A different corpus, a different audience, and deliberately a different set
# of endpoints rather than a flag on the ones above. The export these answers
# come from forbids showing a learner any controller, API or database name,
# and the developer index is nothing else — so the separation is enforced by
# there being no code path from one to the other, rather than by a parameter
# somebody can pass wrongly.
#
# No tools here, unlike /chat. The catalogue is small and flat: retrieval puts
# the right two or three courses in front of the model, and a tool loop would
# add latency and a way to go wrong in exchange for nothing.


@app.get("/learner/health")
def learner_health() -> dict:
    store = _open_learner()
    if store is None:
        return {"ok": False, "code": "not_configured",
                "detail": "this deployment has no learner index; set "
                          "RAG_LEARNER_INDEX_PATH"}
    return {"ok": True, "chunks": store.count(), "model": config.LLM_MODEL,
            "build": store.meta()}


def _learner_hits(store, assessment) -> list[dict]:
    """What to put in front of the model: the chunks found by the English a
    Thai topic word stands for first, then those sharing the question's own
    wording, without repeats, up to RAG_CONTEXT_CHUNKS."""
    sql = """SELECT c.chunk_id, c.kind, c.ref, c.title, c.text,
                    bm25(chunk_fts, 10.0, 3.0) AS score
             FROM chunk_fts JOIN chunk c ON c.rowid = chunk_fts.rowid
             WHERE chunk_fts MATCH ? ORDER BY score LIMIT ?"""
    hits: list[dict] = []
    for expression in (learner_scope.anchor_query(assessment),
                       learner_scope.query(assessment)):
        if not expression or len(hits) >= config.CONTEXT_CHUNKS:
            continue
        seen = {h["chunk_id"] for h in hits}
        for row in store.db.execute(sql, (expression, config.CONTEXT_CHUNKS)):
            if row["chunk_id"] not in seen and len(hits) < config.CONTEXT_CHUNKS:
                hits.append(dict(row))
    return hits


@app.post("/learner/ask", response_model=None,
          dependencies=[Depends(auth.require_key_and_allowance)])
def learner_ask(body: dict) -> JSONResponse | dict:
    """One question about the course catalogue.

    Stateless. A learner asking which course to take is not usually holding a
    conversation, and the answer to "is there a first-aid course" does not
    depend on what they asked before.
    """
    question = (body.get("question") or body.get("message") or "").strip()
    if not question:
        return _failed("empty_question", "no question was supplied", 422)

    store = _open_learner()
    if store is None:
        return _failed("not_configured",
                       "this deployment has no learner index", 503)

    # A greeting is neither a catalogue question nor the weather, and it is
    # very often the first thing anybody types. Answered here, from a fixed
    # string: no retrieval, no model call, and no HTTP 400 in the first
    # exchange somebody has with the assistant.
    if learner_scope.is_greeting(question):
        return {"ok": True, "answer": learner_prompts.GREETING,
                "model": "", "sources": [], "lists": []}

    # Refused before retrieval and before any model call, for the reason in
    # app/learner_scope: once material comes back there is nothing left to
    # refuse on, and four course descriptions plus a question about the
    # weather still produces something shaped like an answer.
    assessment = learner_scope.assess(question, _learner_corpus)
    if not assessment.in_scope:
        # `detail` is what a learner may be shown; `why` is for whoever is
        # reading a log. Putting the measurement in the sentence meant a
        # learner asking about the weather was told how many characters of
        # their message matched the corpus.
        return JSONResponse(
            {"ok": False, "code": "off_topic",
             "detail": "ผู้ช่วยนี้ตอบเฉพาะเรื่องหลักสูตรและการใช้งาน"
                       "ระบบเรียนรู้ ลองถามชื่อหลักสูตรหรือหัวข้อที่สนใจดูครับ",
             "why": assessment.why()},
            status_code=400)

    hits = _learner_hits(store, assessment)
    if not hits:
        return JSONResponse(
            {"ok": False, "code": "no_material",
             "detail": "ไม่พบหลักสูตรหรือหน้าที่ตรงกับที่ถาม "
                       "ลองระบุชื่อหลักสูตรหรือหัวข้อให้ชัดขึ้นอีกนิดครับ",
             "why": assessment.why()},
            status_code=404)

    material = "\n\n".join(f"--- {h['title']} ---\n{h['text']}" for h in hits)
    user = f"คำถาม:\n{question}\n\nข้อมูลจากคลังหลักสูตร:\n{material}"

    budget = llm.Budget(config.TIMEOUT)
    try:
        content, model = llm.ask(learner_prompts.LEARNER, user, budget.remaining())
    except llm.LlmError as exc:
        return _failed(exc.code, exc.message,
                       504 if exc.code == "llm_timeout" else 502)

    return {
        "ok": True,
        "answer": content,
        "model": model,
        # The chunks that were actually put in front of the model, so a
        # reader can check the answer against the catalogue rather than
        # against their memory of it.
        "sources": [h["ref"] for h in hits],
        "lists": [{"ref": h["ref"], "title": h["title"], "text": h["text"],
                   "kind": h["kind"]} for h in hits],
    }


# --------------------------------------------------------------------------
# Replacing the catalogue
# --------------------------------------------------------------------------
# Behind a different key from everything above. See app/auth.require_admin_key:
# the keys that ask questions are held by systems that should not be able to
# replace what the answers are made of.


async def _body_within_limit(request: Request) -> bytes:
    """Read the request body, refusing an oversized one as it arrives.

    Counted while streaming rather than measured afterwards, so a body past
    the ceiling is refused without first being held in memory — and without
    trusting Content-Length, which the sender chooses.

    :raises indexing.Refused: 413 once the ceiling is passed
    """
    limit = config.LEARNER_MAX_UPLOAD
    total, parts = 0, []
    async for part in request.stream():
        total += len(part)
        if total > limit:
            raise indexing.Refused(
                "too_large",
                f"the export is larger than the {limit} byte ceiling "
                f"(RAG_LEARNER_MAX_UPLOAD)", status=413)
        parts.append(part)
    return b"".join(parts)


@app.get("/learner/index", response_model=None,
         dependencies=[Depends(auth.require_admin_key)])
def learner_index_status() -> dict:
    """What catalogue is in service, and what is on disk behind it."""
    return {"ok": True, **indexing.status()}


@app.post("/learner/index", response_model=None,
          dependencies=[Depends(auth.require_admin_key)])
async def learner_index_install(request: Request,
                                force: bool = False) -> JSONResponse | dict:
    """Install a new learner catalogue from an uploaded export.

    The body is the export document itself as JSON — the same file
    ``python -m ingest.learner`` takes. Nothing is overwritten: the build
    writes a new generation and the swap is a pointer move, so a failure
    anywhere in here leaves the catalogue that is already answering
    questions exactly where it was.

    ``?force=true`` overrides the size floor and nothing else. The checks it
    does not override are the ones no operator should be able to wave
    through from a query string: schema, audience, tenant, and the sections
    a learner index must never contain.
    """
    try:
        raw = await _body_within_limit(request)
    except indexing.Refused as refused:
        return _failed(refused.code, refused.detail, refused.status)

    if not raw.strip():
        return _failed("empty_body",
                       "no export was sent; POST the knowledge JSON as the "
                       "request body", 422)

    try:
        document = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as problem:
        return _failed("not_utf8", f"the body is not UTF-8: {problem}", 422)
    except ValueError as problem:
        return _failed("not_json", f"the body is not valid JSON: {problem}", 422)

    # The digest is of the bytes as they arrived, not of anything re-encoded
    # here, so it can be compared against the file the customer still has.
    digest = hashlib.sha256(raw).hexdigest()
    name = os.path.basename(
        request.headers.get("x-export-filename", "").strip()) or "upload.json"

    try:
        # Off the event loop: the build is SQLite and CPU, and holding the
        # loop for it would stall every question in flight.
        result = await run_in_threadpool(
            indexing.install, document,
            source_name=name, source_sha256=digest, force=force)
    except indexing.Refused as refused:
        return _failed(refused.code, refused.detail, refused.status)

    return {"ok": True, **result}


@app.post("/learner/index/rollback", response_model=None,
          dependencies=[Depends(auth.require_admin_key)])
def learner_index_rollback(body: dict | None = None) -> JSONResponse | dict:
    """Point the service back at an earlier catalogue.

    ``{"to": "<generation filename>"}`` names one, and an empty body takes
    the one before the active generation. Here because an export can pass
    every check in this module and still be the wrong export — and when that
    happens the useful answer is one request, not asking the customer to
    find last week's file.
    """
    try:
        return {"ok": True, **indexing.rollback((body or {}).get("to"))}
    except indexing.Refused as refused:
        return _failed(refused.code, refused.detail, refused.status)


# --------------------------------------------------------------------------
# The owner's controls over their own history
# --------------------------------------------------------------------------

@app.get("/conversations", response_model=None,
         dependencies=[Depends(auth.require_key)])
def conversations(user_id: str) -> JSONResponse | dict:
    try:
        chats = _memory()
        return {"ok": True, "usage": chats.usage(user_id),
                "conversations": chats.listing(user_id)}
    except memory.MemoryError_ as exc:
        return _failed(exc.code, exc.message, 400)


@app.get("/conversations/{conversation_id}", response_model=None,
         dependencies=[Depends(auth.require_key)])
def conversation(conversation_id: str, user_id: str,
                 raw: bool = False) -> JSONResponse | dict:
    """The conversation, as turns or as the Markdown file itself.

    ``raw=true`` returns exactly what is on disk. That is the file the format
    promised, and being able to take it away is most of what owning it means.
    """
    try:
        chats = _memory()
        if raw:
            return {"ok": True, "conversation_id": conversation_id,
                    "markdown": chats.raw(user_id, conversation_id)}
        return {"ok": True, "conversation_id": conversation_id,
                "turns": chats.turns(user_id, conversation_id)}
    except memory.MemoryError_ as exc:
        return _failed(exc.code, exc.message, 404)


@app.patch("/conversations/{conversation_id}", response_model=None,
           dependencies=[Depends(auth.require_key)])
def rename(conversation_id: str, body: dict) -> JSONResponse | dict:
    user_id = (body.get("user_id") or "").strip()
    title = (body.get("title") or "").strip()
    if not title:
        return _failed("empty_title", "a title is required", 422)
    try:
        _memory().rename(user_id, conversation_id, title)
        return {"ok": True, "conversation_id": conversation_id, "title": title}
    except memory.MemoryError_ as exc:
        return _failed(exc.code, exc.message, 404)


@app.delete("/conversations/{conversation_id}", response_model=None,
            dependencies=[Depends(auth.require_key)])
def delete(conversation_id: str, user_id: str) -> JSONResponse | dict:
    try:
        _memory().delete(user_id, conversation_id)
        return {"ok": True, "deleted": conversation_id}
    except memory.MemoryError_ as exc:
        return _failed(exc.code, exc.message, 400)


@app.delete("/conversations", response_model=None,
            dependencies=[Depends(auth.require_key)])
def delete_all(user_id: str, confirm: str = "") -> JSONResponse | dict:
    """Everything this account owns.

    ``confirm`` must repeat the user id. Not ceremony: this endpoint is one
    stray request away from erasing somebody's entire history, and there is no
    undo behind it — the files are removed, not flagged.
    """
    if confirm != user_id:
        return _failed("not_confirmed",
                       "pass confirm=<user_id> to delete every conversation "
                       "this account owns; there is no undo", 428)
    try:
        removed = _memory().delete_all(user_id)
        return {"ok": True, "deleted": removed}
    except memory.MemoryError_ as exc:
        return _failed(exc.code, exc.message, 400)
