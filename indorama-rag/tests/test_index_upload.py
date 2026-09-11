"""Replacing the catalogue over HTTP, and everything that must refuse to.

The feature exists because the index is a build artefact and we were the only
ones who could rebuild it, which made every answer as fresh as our queue. What
these tests are actually about is the other half: an endpoint that replaces
what every learner is told is an endpoint that can break what every learner is
told, and the interesting cases are the ones where a plausible file arrives and
should not be installed.

The case worth naming is :func:`test_a_half_finished_export_is_refused`. An
export truncated by a query that timed out on the LMS side is valid JSON with
the right schema, the right audience and nothing malformed anywhere in it. No
structural check can catch it. It is caught by noticing that the catalogue just
lost most of its courses, which is a judgement about plausibility rather than
correctness — which is why it is the one check ``force`` can wave through.
"""

import copy
import json
import os

import pytest
from fastapi.testclient import TestClient

from app import config, indexing, main

ADMIN = "admin-key-for-tests"


def export(courses: int = 4, **overrides) -> dict:
    """A well-formed learner export with a given number of courses."""
    document = {
        "schema_version": "1.0.0",
        "document_type": "learner_lms_knowledge",
        "generated_at": "2026-09-10T00:00:00+00:00",
        "audience": "learner",
        "tenant": {"company_id": 1},
        "usage_rules": ["Use learner_routes URLs for navigation answers."],
        "excluded_data": ["user profiles", "enrollment records"],
        "statistics": {"courses": courses},
        "learner_routes": [
            {"id": "course_catalog",
             "title": {"th": "ค้นหาหลักสูตร", "en": "Course catalog"},
             "purpose": {"th": "ค้นหาและเลือกดูหลักสูตรทั้งหมด"},
             "url": "https://example.test/courses"},
        ],
        "courses": [
            {"id": n, "alias": f"course-{n}", "duration_minutes": 60,
             "detail_url": f"https://example.test/learning/detail/{n}",
             "translations": [
                 {"language": "thai", "title": f"หลักสูตรที่ {n}",
                  "description": "รายละเอียดหลักสูตร"},
                 {"language": "english", "title": f"Course {n}",
                  "description": "Course description"},
             ]}
            for n in range(1, courses + 1)
        ],
    }
    document.update(overrides)
    return document


@pytest.fixture
def service(tmp_path, monkeypatch):
    """A client with an empty catalogue directory and uploads switched on."""
    monkeypatch.setattr(config, "LEARNER_INDEX_PATH",
                        str(tmp_path / "learner-index.sqlite"))
    monkeypatch.setattr(config, "ADMIN_KEY", ADMIN)
    monkeypatch.setattr(config, "LEARNER_TENANT", "")
    monkeypatch.setattr(config, "LEARNER_MIN_RATIO", 0.5)
    monkeypatch.setattr(config, "LEARNER_KEEP", 5)
    monkeypatch.setattr(config, "API_KEYS", {})
    # The service caches the index it opened; each test starts having opened
    # nothing.
    monkeypatch.setattr(main, "_learner", None)
    monkeypatch.setattr(main, "_learner_corpus", "")
    monkeypatch.setattr(main, "_learner_path", "")
    with TestClient(main.app) as client:
        yield client


def upload(client, document, **params):
    return client.post("/learner/index", params=params,
                       headers={"X-Admin-Key": ADMIN,
                                "Content-Type": "application/json"},
                       content=json.dumps(document, ensure_ascii=False).encode())


def served_courses() -> int:
    """How many courses the catalogue currently being served was built from."""
    store = main._open_learner()
    assert store is not None, "no catalogue is in service"
    return json.loads(store.meta()["courses"])


# --------------------------------------------------------------------------
# Installing
# --------------------------------------------------------------------------

def test_an_upload_is_served_without_a_restart(service):
    """The whole point of the feature, stated as one assertion.

    The earlier behaviour opened the index once and held it forever, so an
    upload changed a file nobody read again until the container restarted.
    That failure is invisible from the outside: the upload returns 200 and
    the answers do not change.
    """
    assert upload(service, export(courses=4)).status_code == 200
    assert served_courses() == 4

    assert upload(service, export(courses=6)).status_code == 200
    assert served_courses() == 6


def test_the_report_says_what_was_replaced(service):
    upload(service, export(courses=4))
    body = upload(service, export(courses=5)).json()

    assert body["ok"] is True
    assert body["build"]["courses"] == 5
    assert body["replaced"]["courses"] == 4
    assert body["build"]["source_sha256"], "the digest of what arrived"


def test_the_first_upload_replaces_nothing(service):
    assert upload(service, export()).json()["replaced"] is None


def test_the_export_filename_is_recorded_when_offered(service):
    response = service.post(
        "/learner/index",
        headers={"X-Admin-Key": ADMIN,
                 "X-Export-Filename": "lms-agent-knowledge-company-1.json"},
        content=json.dumps(export()).encode())
    assert response.json()["build"]["source_file"] == \
        "lms-agent-knowledge-company-1.json"


def test_each_upload_is_a_new_generation_and_the_old_one_survives(service):
    upload(service, export(courses=4))
    upload(service, export(courses=6))

    names = [g["name"] for g in indexing.generations()]
    assert len(names) == 2, "the replaced catalogue is still on disk"
    assert sum(g["active"] for g in indexing.generations()) == 1


# --------------------------------------------------------------------------
# What must not be installed
# --------------------------------------------------------------------------

def test_a_half_finished_export_is_refused(service):
    """Valid JSON, correct schema, most of the catalogue missing.

    This is what an export truncated by a timeout looks like, and nothing
    about its structure is wrong. Refused on plausibility instead.
    """
    upload(service, export(courses=10))
    response = upload(service, export(courses=2))

    assert response.status_code == 409
    assert response.json()["code"] == "catalogue_shrank"
    assert served_courses() == 10, "the good catalogue is still serving"


def test_a_real_shrink_can_be_forced_through(service):
    upload(service, export(courses=10))
    assert upload(service, export(courses=2), force="true").status_code == 200
    assert served_courses() == 2


def test_an_empty_catalogue_is_refused_even_as_the_first_upload(service):
    response = upload(service, export(courses=0))
    assert response.status_code == 409
    assert response.json()["code"] == "empty_catalogue"


@pytest.mark.parametrize("overrides,code", [
    ({"schema_version": "2.0.0"}, "unsupported_schema"),
    ({"document_type": "developer_lms_knowledge"}, "wrong_document"),
    ({"audience": "developer"}, "wrong_audience"),
])
def test_the_wrong_kind_of_file_is_refused(service, overrides, code):
    response = upload(service, export(**overrides))
    assert response.status_code == 422
    assert response.json()["code"] == code


def test_a_courses_field_that_is_not_a_list_is_refused(service):
    document = export()
    document["courses"] = "all of them"
    response = upload(service, document)
    assert response.status_code == 422
    assert response.json()["code"] == "no_courses"


def test_an_export_carrying_personal_data_is_refused(service):
    """The check the command line makes, made by the same function.

    An export that started shipping enrolment records would otherwise be
    indexed and served to whoever asks — the learner index is the one place
    it must never reach.
    """
    response = upload(service, export(enrollments=[{"user_id": 4, "course": 1}]))
    assert response.status_code == 422
    assert response.json()["code"] == "sensitive_data"


def test_another_companys_export_is_refused_when_a_tenant_is_set(service,
                                                                 monkeypatch):
    monkeypatch.setattr(config, "LEARNER_TENANT", "1")
    upload(service, export(courses=4))

    response = upload(service, export(courses=4, tenant={"company_id": 2}))
    assert response.status_code == 409
    assert response.json()["code"] == "wrong_tenant"
    assert served_courses() == 4


def test_a_refused_upload_leaves_no_generation_behind(service):
    upload(service, export(courses=4))
    before = [g["name"] for g in indexing.generations()]

    upload(service, export(courses=4, audience="developer"))

    assert [g["name"] for g in indexing.generations()] == before


@pytest.mark.parametrize("body,code", [
    (b"", "empty_body"),
    (b"not json at all", "not_json"),
    (b'["a list"]', "not_an_object"),
])
def test_a_body_that_is_not_an_export_is_refused(service, body, code):
    response = service.post("/learner/index",
                            headers={"X-Admin-Key": ADMIN}, content=body)
    assert response.json()["code"] == code


def test_an_oversized_export_is_refused(service, monkeypatch):
    monkeypatch.setattr(config, "LEARNER_MAX_UPLOAD", 500)
    response = upload(service, export(courses=20))
    assert response.status_code == 413
    assert response.json()["code"] == "too_large"


# --------------------------------------------------------------------------
# Who may replace it
# --------------------------------------------------------------------------

def test_uploading_needs_the_admin_key(service):
    response = service.post("/learner/index", content=json.dumps(export()).encode())
    assert response.status_code == 401


def test_a_read_key_cannot_replace_the_catalogue(service, monkeypatch):
    """The separation the second key exists for.

    The LMS back end holds an agent key so it can ask questions. If that key
    also installed catalogues, then every place it is stored — a config file,
    an environment listing, a log of a failed request — would be a place the
    catalogue can be overwritten from.
    """
    monkeypatch.setattr(config, "API_KEYS", {"lms": "key-lms"})
    response = service.post("/learner/index",
                            headers={"X-Agent-Key": "key-lms"},
                            content=json.dumps(export()).encode())
    assert response.status_code == 401


def test_uploads_are_off_until_an_admin_key_is_configured(service, monkeypatch):
    """Unset disables rather than opens.

    ``API_KEYS`` empty means "no check", which is right for a laptop. The
    same default here would mean anyone who can reach the port may replace
    what every learner is told.
    """
    monkeypatch.setattr(config, "ADMIN_KEY", "")
    response = service.post("/learner/index", content=json.dumps(export()).encode())
    assert response.status_code == 403
    assert "admin_disabled" in response.json()["detail"]


# --------------------------------------------------------------------------
# Going back
# --------------------------------------------------------------------------

def test_rollback_returns_the_previous_catalogue_to_service(service):
    """For the export that passes every check and is still wrong."""
    upload(service, export(courses=10))
    upload(service, export(courses=6))
    assert served_courses() == 6

    response = service.post("/learner/index/rollback",
                            headers={"X-Admin-Key": ADMIN}, json={})
    assert response.status_code == 200
    assert served_courses() == 10


def test_rollback_can_name_a_generation(service):
    upload(service, export(courses=10))
    wanted = indexing.generations()[0]["name"]
    upload(service, export(courses=6))
    upload(service, export(courses=7))

    service.post("/learner/index/rollback",
                 headers={"X-Admin-Key": ADMIN}, json={"to": wanted})
    assert served_courses() == 10


def test_the_first_upload_can_be_rolled_back_to_what_we_built(service, tmp_path):
    """The upload most likely to need undoing is the first one.

    Until an upload happens the catalogue is whatever the command line built,
    stored under the configured name rather than a generation name. Counting
    only generations as rollback targets made the customer's first attempt
    the one attempt they could not take back — on their real catalogue,
    with nothing else on disk to return to.
    """
    from ingest import learner as build_learner

    source = tmp_path / "export.json"
    source.write_text(json.dumps(export(courses=8)), encoding="utf-8")
    build_learner.build(str(source), config.LEARNER_INDEX_PATH,
                        str(tmp_path / "report.json"))
    assert served_courses() == 8

    upload(service, export(courses=9))
    assert served_courses() == 9

    response = service.post("/learner/index/rollback",
                            headers={"X-Admin-Key": ADMIN}, json={})
    assert response.status_code == 200
    assert served_courses() == 8


def test_the_command_line_index_is_never_pruned(service, tmp_path,
                                                monkeypatch):
    """It is the floor of the rollback list, not a generation competing for
    the keep count."""
    from ingest import learner as build_learner

    monkeypatch.setattr(config, "LEARNER_KEEP", 1)
    source = tmp_path / "export.json"
    source.write_text(json.dumps(export(courses=8)), encoding="utf-8")
    build_learner.build(str(source), config.LEARNER_INDEX_PATH,
                        str(tmp_path / "report.json"))

    for courses in (9, 10, 11):
        upload(service, export(courses=courses))

    assert os.path.exists(config.LEARNER_INDEX_PATH)
    assert any(t["base"] for t in indexing.rollback_targets())


def test_rollback_with_nothing_to_go_back_to_says_so(service):
    upload(service, export(courses=4))
    response = service.post("/learner/index/rollback",
                            headers={"X-Admin-Key": ADMIN}, json={})
    assert response.status_code == 409
    assert response.json()["code"] == "nothing_earlier"


def test_rollback_refuses_a_name_it_does_not_have(service):
    upload(service, export(courses=4))
    response = service.post("/learner/index/rollback",
                            headers={"X-Admin-Key": ADMIN},
                            json={"to": "learner-index-19990101T000000Z.sqlite"})
    assert response.status_code == 404


# --------------------------------------------------------------------------
# Status, and what came before this endpoint
# --------------------------------------------------------------------------

def test_status_reports_the_catalogue_and_the_rules_it_applies(service):
    upload(service, export(courses=4))
    body = service.get("/learner/index",
                       headers={"X-Admin-Key": ADMIN}).json()

    assert body["exists"] is True
    assert body["uploads_enabled"] is True
    assert body["build"]["courses"] == 4
    assert body["accepts"]["schema_versions"] == ["1.0.0"]


def test_an_index_built_by_the_command_line_is_still_served(service, tmp_path):
    """Backward compatibility, which is not a courtesy here.

    Every deployment that exists today has an index at the configured path
    and no pointer beside it. If this module only ever looked for a pointer,
    installing this release would take those catalogues out of service.
    """
    from ingest import learner as build_learner

    source = tmp_path / "export.json"
    source.write_text(json.dumps(export(courses=3)), encoding="utf-8")
    build_learner.build(str(source), config.LEARNER_INDEX_PATH,
                        str(tmp_path / "report.json"))

    assert indexing.generations() == [], "nothing uploaded yet"
    assert served_courses() == 3


def test_an_upload_takes_over_from_a_command_line_index(service, tmp_path):
    from ingest import learner as build_learner

    source = tmp_path / "export.json"
    source.write_text(json.dumps(export(courses=3)), encoding="utf-8")
    build_learner.build(str(source), config.LEARNER_INDEX_PATH,
                        str(tmp_path / "report.json"))
    assert served_courses() == 3

    upload(service, export(courses=5), force="true")
    assert served_courses() == 5


def test_a_stale_pointer_falls_back_instead_of_failing(service, tmp_path):
    """A generation deleted by hand should not take the service down."""
    upload(service, export(courses=4))
    for entry in indexing.generations():
        (tmp_path / entry["name"]).unlink()

    # The pointer still names a file that is gone; nothing configured remains.
    assert main._open_learner() is None
    assert indexing.status()["exists"] is False


def test_two_uploads_in_the_same_second_do_not_collide(service):
    """The generation name carries a whole-second timestamp."""
    for courses in (4, 5, 6):
        assert upload(service, export(courses=courses)).status_code == 200
    assert len({g["name"] for g in indexing.generations()}) == 3
    assert served_courses() == 6


def test_old_generations_are_pruned_but_the_active_one_never_is(service,
                                                                monkeypatch):
    monkeypatch.setattr(config, "LEARNER_KEEP", 2)
    for courses in (4, 5, 6, 7):
        upload(service, export(courses=courses))

    remaining = indexing.generations()
    assert len(remaining) <= 2
    assert any(g["active"] for g in remaining)
    assert served_courses() == 7


def test_a_build_that_fails_leaves_the_old_catalogue_serving(service,
                                                             monkeypatch):
    """Nothing is overwritten, so a failure halfway is not a broken index."""
    upload(service, export(courses=4))

    def explode(*args, **kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(indexing.build_learner, "build_document", explode)
    response = upload(service, export(courses=5))

    assert response.status_code == 500
    assert response.json()["code"] == "build_failed"
    assert served_courses() == 4
    assert len(indexing.generations()) == 1, "no half-built file left behind"


def test_the_developer_index_is_untouched_by_any_of_this(service):
    """Two indexes, and only one of them has an upload endpoint.

    The developer corpus is controller, API and table names — the material
    the learner export's own usage_rules forbid showing a learner. Nothing
    here writes to it, and there is no route that would.
    """
    upload(service, export(courses=4))
    assert indexing.active_path() != config.INDEX_PATH
    routes = {r.path for r in main.app.routes}
    assert "/learner/index" in routes
    assert "/index" not in routes


def test_the_export_document_is_not_mutated_by_installing_it(service):
    """The caller's dict is theirs; a builder that edits it in place would
    make a retry send something different from what was sent the first time."""
    document = export(courses=4)
    original = copy.deepcopy(document)
    upload(service, document)
    assert document == original
