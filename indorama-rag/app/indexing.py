"""Replacing the learner catalogue while the service is answering questions.

The catalogue is a build artefact of one export. Until this module existed the
only way to replace it was a command line on our machine, which made the
freshness of every answer a function of our queue: the first deployment spent
six days telling learners that courses added the week before did not exist.

**The new index is never written over the old one.** Each upload builds a
generation of its own and the active one is named by a pointer file, swapped
with :func:`os.replace` once the build has succeeded. Three things follow, and
all three are the reason for doing it this way rather than writing in place:

* A build that fails leaves the old catalogue serving. There is no window in
  which the file exists but is half-written, because the file being read is
  never the file being written.
* SQLite connections already open keep reading the generation they opened.
  Overwriting the active file would mean deleting a file with open handles,
  which on Windows fails outright and on Linux succeeds in the worst way —
  the readers carry on against an unlinked inode and never see the update.
* Rollback is rewriting one line, because the previous catalogue is still on
  disk. An export can be valid, pass every check here, and still be wrong.

What this module refuses is as much of its job as what it installs. An export
is rejected before anything is built when it is the wrong schema, the wrong
audience, the wrong tenant, or carries a section the learner index must never
hold; and after those, when it is so much smaller than the catalogue it would
replace that the likeliest explanation is a partial export rather than a
smaller catalogue. See :data:`app.config.LEARNER_MIN_RATIO`.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time

from . import config, store as store_mod
from ingest import learner as build_learner

# One upload at a time. Two concurrent builds would race on the pointer and
# leave the loser's generation on disk with nothing naming it; the lock is
# cheaper than reconciling that afterwards.
_lock = threading.Lock()

# Fixed width, to the microsecond, so that sorting the filenames is sorting
# them by age. An earlier version stamped to the second and disambiguated a
# collision with a ``-1`` suffix, which quietly inverted the order it was
# there to preserve: ``...54Z-1.sqlite`` sorts *before* ``...54Z.sqlite``
# because ``-`` is below ``.``, so the newest generation was read as the
# oldest. Pruning then deleted the wrong file and rollback offered the wrong
# one. A wider stamp has no second field to disagree with the first.
_STAMP = "%Y%m%dT%H%M%S"
_STAMP_DIGITS = 12  # %H%M%S plus six of microseconds


class Refused(Exception):
    """The export will not be installed, and the caller is told which rule.

    Carries the HTTP status because the reasons are genuinely different
    kinds of wrong: a malformed body is the caller's mistake, a schema this
    build cannot read is ours, and a catalogue that shrank by half is neither
    — it is a question only a person can answer.
    """

    def __init__(self, code: str, detail: str, status: int = 422):
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status


# --------------------------------------------------------------------------
# Where the catalogue lives
# --------------------------------------------------------------------------

def _base() -> str:
    return config.LEARNER_INDEX_PATH


def _directory() -> str:
    return os.path.dirname(os.path.abspath(_base())) or "."


def _stem() -> str:
    """``learner-index`` out of ``/srv/data/learner-index.sqlite``."""
    return os.path.splitext(os.path.basename(_base()))[0]


def _extension() -> str:
    return os.path.splitext(_base())[1] or ".sqlite"


def _pointer_path() -> str:
    return os.path.abspath(_base()) + ".active"


def _generation_pattern() -> re.Pattern:
    return re.compile(
        rf"^{re.escape(_stem())}-\d{{8}}T\d{{{_STAMP_DIGITS}}}Z"
        rf"{re.escape(_extension())}$")


def active_path() -> str:
    """The index the service should be reading, absolute.

    The pointer when there is one and it names a file that exists, and the
    configured path otherwise — so an index built by ``python -m
    ingest.learner`` before this module existed keeps being served, and a
    pointer left behind by a generation somebody deleted by hand falls back
    instead of failing.
    """
    base = _base()
    if not base:
        return ""
    try:
        with open(_pointer_path(), encoding="utf-8") as handle:
            named = os.path.basename(handle.read().strip())
    except OSError:
        return os.path.abspath(base)
    if not named:
        return os.path.abspath(base)
    candidate = os.path.join(_directory(), named)
    return candidate if os.path.exists(candidate) else os.path.abspath(base)


def _point_at(filename: str) -> None:
    """Name the active generation, atomically.

    Written to a temporary file and moved into place. The pointer is the one
    file here that is never held open by a reader, which is what makes the
    move safe on Windows as well as Linux — and it is why the pointer is a
    separate file rather than a row in the index it names.
    """
    pointer = _pointer_path()
    temporary = pointer + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        handle.write(filename)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, pointer)


def generations() -> list[dict]:
    """Every catalogue on disk, newest first.

    The timestamp is in the filename and sorts lexically, so this needs no
    stat call to order and no metadata to trust.
    """
    pattern = _generation_pattern()
    directory = _directory()
    active = active_path()
    try:
        names = sorted((n for n in os.listdir(directory) if pattern.match(n)),
                       reverse=True)
    except OSError:
        return []
    out = []
    for name in names:
        path = os.path.join(directory, name)
        try:
            size = os.path.getsize(path)
        except OSError:
            continue
        out.append({"name": name, "bytes": size, "base": False,
                    "active": os.path.abspath(path) == os.path.abspath(active)})
    return out


def rollback_targets() -> list[dict]:
    """Every catalogue that can be put back into service, newest first.

    The uploaded generations, and then the index the command line writes if
    it is still on disk. That last one is why this is a separate list from
    :func:`generations`: on the day a customer starts uploading, the
    catalogue they may want back is the one we built for them, and it is not
    named like a generation. Leaving it out meant the first upload was the
    one upload that could not be undone — which is the one most likely to
    need it.

    It is last because it predates every upload, and it is never pruned.
    """
    targets = generations()
    base = os.path.abspath(_base()) if _base() else ""
    if base and os.path.exists(base):
        try:
            size = os.path.getsize(base)
        except OSError:
            return targets
        targets.append({
            "name": os.path.basename(base), "bytes": size, "base": True,
            "active": base == os.path.abspath(active_path())})
    return targets


def _prune() -> None:
    """Delete the oldest generations past the keep count.

    Best effort by design. A generation another thread still has open cannot
    be deleted on Windows, and the correct response to that is to leave it and
    try again after the next upload — not to fail an install that has already
    succeeded, and not to force the file away from a reader mid-question.
    """
    keep = max(1, config.LEARNER_KEEP)
    for entry in generations()[keep:]:
        if entry["active"]:
            continue
        try:
            path = os.path.join(_directory(), entry["name"])
            os.remove(path)
            report = os.path.splitext(path)[0] + ".report.json"
            if os.path.exists(report):
                os.remove(report)
        except OSError:
            continue


# --------------------------------------------------------------------------
# What may be installed
# --------------------------------------------------------------------------

def _current_report() -> dict:
    """The build report of the catalogue in service, or an empty dict."""
    path = active_path()
    if not path or not os.path.exists(path):
        return {}
    store = store_mod.Store(path)
    try:
        raw = store.meta()
    except Exception:
        return {}
    finally:
        store.close()
    out = {}
    for key, value in raw.items():
        try:
            out[key] = json.loads(value)
        except (TypeError, ValueError):
            out[key] = value
    return out


def validate(document: dict) -> None:
    """Refuse an export that is not this deployment's, before anything is built.

    Every check here is cheap and every one of them has a failure it is named
    after. They run before the build because a rejected export should cost a
    JSON parse, not a rebuilt index that is then thrown away.

    :raises Refused: naming the rule that stopped it
    """
    if not isinstance(document, dict):
        raise Refused("not_an_object",
                      "the body is valid JSON but not an object; this endpoint "
                      "takes the export document itself, not an array or a string")

    schema = document.get("schema_version")
    if config.LEARNER_SCHEMAS and schema not in config.LEARNER_SCHEMAS:
        raise Refused(
            "unsupported_schema",
            f"this build reads export schema "
            f"{', '.join(sorted(config.LEARNER_SCHEMAS))} and the file says "
            f"{schema!r}. A newer export is refused rather than read as far as "
            f"it goes: a catalogue missing whatever the new schema added looks "
            f"correct until somebody asks about it.")

    kind = document.get("document_type")
    if kind != "learner_lms_knowledge":
        raise Refused(
            "wrong_document",
            f"document_type is {kind!r}, expected 'learner_lms_knowledge'")

    if document.get("audience") != "learner":
        raise Refused(
            "wrong_audience",
            f"audience is {document.get('audience')!r}, expected 'learner'. "
            f"The developer export goes to a different index on purpose — it "
            f"is controller, API and table names, which learners must never "
            f"be shown.")

    # The same refusal the command line makes, from the same function, so the
    # two paths cannot drift into disagreeing about what is sensitive.
    try:
        build_learner.check_nothing_sensitive(document)
    except build_learner.ExportProblem as problem:
        raise Refused("sensitive_data", str(problem)) from problem

    if config.LEARNER_TENANT:
        tenant = document.get("tenant") or {}
        arrived = str(tenant.get("company_id", ""))
        if arrived != config.LEARNER_TENANT:
            raise Refused(
                "wrong_tenant",
                f"this deployment serves company_id {config.LEARNER_TENANT} "
                f"and the export is for {arrived or 'none stated'}. Installing "
                f"it would answer one company's learners from another's "
                f"catalogue, with nothing in the reply to say so.",
                status=409)

    courses = document.get("courses")
    if not isinstance(courses, list):
        raise Refused("no_courses",
                      "the export has no 'courses' list; a catalogue without "
                      "courses is never a correct export")


def _check_size(document: dict, force: bool) -> dict:
    """Refuse a catalogue that shrank more than a real edit plausibly could.

    :return: what the comparison found, for the response
    :raises Refused: when the drop is past the floor and ``force`` is not set
    """
    incoming = len(document.get("courses") or [])
    previous = _current_report().get("courses") or 0
    verdict = {"courses_now": previous, "courses_incoming": incoming,
               "floor_ratio": config.LEARNER_MIN_RATIO, "forced": force}

    if incoming == 0:
        if not force:
            raise Refused(
                "empty_catalogue",
                "the export contains no courses at all. Installing it would "
                "leave every learner told that nothing exists; send "
                "force=true if the catalogue really is empty.",
                status=409)
        return verdict

    if force or config.LEARNER_MIN_RATIO <= 0 or not previous:
        return verdict

    floor = previous * config.LEARNER_MIN_RATIO
    if incoming < floor:
        raise Refused(
            "catalogue_shrank",
            f"the export has {incoming} courses and the catalogue in service "
            f"has {previous}, which is below the {config.LEARNER_MIN_RATIO:.0%} "
            f"floor. This is what a half-finished export looks like — valid "
            f"JSON, nothing malformed, most of the courses missing. If the "
            f"catalogue really did shrink, send force=true.",
            status=409)
    return verdict


# --------------------------------------------------------------------------
# Installing
# --------------------------------------------------------------------------

def _stamp_now() -> str:
    """``20260910T035454123456Z`` — sortable, and unique in practice."""
    now = time.time()
    whole, fraction = divmod(now, 1)
    return (time.strftime(_STAMP, time.gmtime(whole))
            + f"{int(fraction * 1_000_000):06d}Z")


def _new_generation_path() -> str:
    """A path for this build that no earlier build has taken.

    Retried against the clock rather than made unique with a suffix, because
    the name is also the sort key — see :data:`_STAMP`.
    """
    directory = _directory()
    for _ in range(1000):
        candidate = os.path.join(
            directory, f"{_stem()}-{_stamp_now()}{_extension()}")
        if not os.path.exists(candidate):
            return candidate
    raise Refused("no_generation_name",
                  "could not find an unused generation filename, which means "
                  "the clock is not advancing", status=500)


def install(document: dict, *, source_name: str = "", source_sha256: str = "",
            force: bool = False) -> dict:
    """Validate, build and swap in a new learner catalogue.

    :param document: the parsed export
    :param source_name: what to record as the origin, for the build report
    :param source_sha256: digest of the bytes as they arrived
    :param force: install despite the size floor
    :return: the build report, plus what the swap replaced
    :raises Refused: with a code the caller can branch on
    """
    if not _base():
        raise Refused(
            "not_configured",
            "this deployment has no RAG_LEARNER_INDEX_PATH, so there is no "
            "catalogue to replace", status=503)

    validate(document)

    with _lock:
        size = _check_size(document, force)
        previous = _current_report()
        os.makedirs(_directory(), exist_ok=True)
        index_path = _new_generation_path()
        report_path = os.path.splitext(index_path)[0] + ".report.json"

        try:
            report = build_learner.build_document(
                document, index_path, report_path,
                source_name=source_name, source_sha256=source_sha256)
        except build_learner.ExportProblem as problem:
            _discard(index_path, report_path)
            raise Refused("export_problem", str(problem)) from problem
        except Exception as problem:
            # The build failed partway and left a file that is not a
            # catalogue. Nothing has been swapped, so the service is still
            # answering from the previous generation — but the half-built
            # file has to go, or the next prune will count it as a rollback
            # target.
            _discard(index_path, report_path)
            raise Refused("build_failed",
                          f"the export parsed but could not be indexed: "
                          f"{problem}", status=500) from problem

        _point_at(os.path.basename(index_path))
        _prune()

    return {
        "installed": os.path.basename(index_path),
        "build": report,
        "replaced": {
            "source_file": previous.get("source_file"),
            "export_generated_at": previous.get("export_generated_at"),
            "courses": previous.get("courses"),
        } if previous else None,
        "size_check": size,
    }


def _discard(*paths: str) -> None:
    for path in paths:
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError:
            continue


def rollback(to: str | None = None) -> dict:
    """Point the service back at an earlier catalogue.

    :param to: a generation filename; the one before the active one by default
    :return: which generation is now active
    :raises Refused: when there is nothing to roll back to
    """
    with _lock:
        available = rollback_targets()
        if not available:
            raise Refused("no_generations",
                          "no catalogues are on disk, so there is nothing to "
                          "roll back to", status=409)

        if to:
            target = next((g for g in available
                           if g["name"] == os.path.basename(to)), None)
            if target is None:
                raise Refused(
                    "unknown_generation",
                    f"{to!r} is not one of the catalogues on disk: "
                    f"{', '.join(g['name'] for g in available)}", status=404)
        else:
            earlier = [g for g in available if not g["active"]]
            if not earlier:
                raise Refused(
                    "nothing_earlier",
                    "the active catalogue is the only one on disk", status=409)
            target = earlier[0]

        _point_at(target["name"])

    return {"active": target["name"], "generations": generations(),
            "rollback_targets": rollback_targets()}


def status() -> dict:
    """What is in service and what is on disk behind it."""
    path = active_path()
    return {
        "configured": bool(_base()),
        "active_path": path,
        "exists": bool(path) and os.path.exists(path),
        "uploads_enabled": bool(config.ADMIN_KEY),
        "build": _current_report(),
        "generations": generations(),
        "rollback_targets": rollback_targets(),
        "accepts": {
            "schema_versions": sorted(config.LEARNER_SCHEMAS),
            "tenant": config.LEARNER_TENANT or "any",
            "min_ratio": config.LEARNER_MIN_RATIO,
            "max_upload_bytes": config.LEARNER_MAX_UPLOAD,
            "keep_generations": config.LEARNER_KEEP,
        },
    }
