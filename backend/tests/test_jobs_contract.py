"""Background jobs (queueing, cancellation, retry), migrations, API contract and storage."""

from __future__ import annotations

import os
import uuid

import pytest
from sqlalchemy import select

from app import jobs
from app.db import session_scope
from app.models import Fingerprint, Job
from tests.conftest import API, alembic_config, files, jpeg, make_user


def _sensor_with_refs(c, seed: int, n: int = 4) -> str:
    dev = c.post(f"{API}/devices", json={"name": "D", "pipeline_class": "conventional"}).json()
    sid = c.post(f"{API}/devices/{dev['id']}/sensors", json={"name": "S"}).json()["id"]
    assert c.post(f"{API}/sensors/{sid}/references", files=files([(f"r{i}.jpg", jpeg(seed, i, True)) for i in range(n)])).json()["accepted"] == n
    return sid


def _burst_worker():
    from rq import Queue, SimpleWorker

    from app.deps import get_redis

    conn = get_redis()
    SimpleWorker([Queue(jobs.QUEUE_NAME, connection=conn)], connection=conn).work(burst=True)


def test_job_runs_through_the_real_redis_queue(app, settings):
    settings.jobs_inline = False
    c = make_user(app)
    sid = _sensor_with_refs(c, 91)
    started = c.post(f"{API}/sensors/{sid}/fingerprints").json()
    assert started["job"]["status"] == "queued" and started["fingerprint"]["status"] == "pending"
    assert c.post(f"{API}/sensors/{sid}/fingerprints").json()["error"]["code"] == "fingerprint_in_progress"
    assert c.get(f"{API}/jobs", params={"active": True}).json()["total"] == 1
    _burst_worker()
    job = c.get(f"{API}/jobs/{started['job']['id']}").json()
    assert job["status"] == "succeeded" and job["progress"] == 1.0 and job["attempts"] == 1 and job["finished_at"]
    assert c.get(f"{API}/fingerprints/{started['fingerprint']['id']}").json()["status"] == "ready"
    assert c.get(f"{API}/jobs", params={"active": True}).json()["total"] == 0


def test_queued_job_can_be_cancelled_and_is_then_skipped(app, settings):
    settings.jobs_inline = False
    c = make_user(app)
    sid = _sensor_with_refs(c, 92)
    started = c.post(f"{API}/sensors/{sid}/fingerprints").json()
    r = c.post(f"{API}/jobs/{started['job']['id']}/cancel")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert c.post(f"{API}/jobs/{started['job']['id']}/cancel").json()["error"]["code"] == "job_finished"
    _burst_worker()  # the worker picks the message up and must do nothing
    fp = c.get(f"{API}/fingerprints/{started['fingerprint']['id']}").json()
    assert fp["status"] == "cancelled" and fp["digest"] is None
    assert c.get(f"{API}/sensors/{sid}").json()["active_fingerprint_id"] is None
    # A new fingerprint can be requested afterwards.
    settings.jobs_inline = True
    assert c.post(f"{API}/sensors/{sid}/fingerprints").json()["job"]["status"] == "succeeded"


def test_running_job_stops_at_next_checkpoint_when_cancelled(app, monkeypatch):
    c = make_user(app)
    sid = _sensor_with_refs(c, 93, n=6)
    real = jobs._Reporter.progress
    state = {"n": 0}

    def progress(self, stage, done, total):
        state["n"] += 1
        if state["n"] == 3:  # user presses cancel while the job is running
            with session_scope() as db:
                db.get(Job, self.job_id).cancel_requested = True
            self._last_check = 0.0
        return real(self, stage, done, total)

    monkeypatch.setattr(jobs._Reporter, "progress", progress)
    started = c.post(f"{API}/sensors/{sid}/fingerprints").json()
    job = c.get(f"{API}/jobs/{started['job']['id']}").json()
    assert job["status"] == "cancelled" and job["error"] == "Cancelled by user."
    assert c.get(f"{API}/fingerprints/{started['fingerprint']['id']}").json()["status"] == "cancelled"


def test_transient_failures_are_retried_then_reported_without_leaking_details(app, settings, monkeypatch):
    settings.jobs_inline = False
    c = make_user(app)
    sid = _sensor_with_refs(c, 94)
    started = c.post(f"{API}/sensors/{sid}/fingerprints").json()
    jid = started["job"]["id"]
    calls = {"n": 0}
    real = jobs.HANDLERS["fingerprint"]

    def flaky(job_id):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionError("storage backend at 10.0.0.5:9000 refused connection (secret detail)")
        return real(job_id)

    monkeypatch.setitem(jobs.HANDLERS, "fingerprint", flaky)
    for attempt in (1, 2):
        jobs.execute(jid)  # fails, and puts itself back on the queue
        j = c.get(f"{API}/jobs/{jid}").json()
        assert j["status"] == "queued" and j["stage"] == "retrying" and j["attempts"] == attempt
    jobs.execute(jid)
    j = c.get(f"{API}/jobs/{jid}").json()
    assert j["status"] == "succeeded" and j["attempts"] == 3

    # A job that keeps failing ends as failed with a generic message.
    sid2 = _sensor_with_refs(c, 95)
    started2 = c.post(f"{API}/sensors/{sid2}/fingerprints").json()
    monkeypatch.setitem(jobs.HANDLERS, "fingerprint", lambda job_id: (_ for _ in ()).throw(ConnectionError("10.0.0.5 secret detail")))
    for _ in range(jobs.MAX_ATTEMPTS):
        jobs.execute(started2["job"]["id"])
    j2 = c.get(f"{API}/jobs/{started2['job']['id']}").json()
    assert j2["status"] == "failed" and "secret" not in j2["error"] and "10.0.0.5" not in j2["error"]
    fp2 = c.get(f"{API}/fingerprints/{started2['fingerprint']['id']}").json()
    assert fp2["status"] == "failed" and "internal error" in fp2["error"].lower()
    # Executing a finished job again is a no-op.
    jobs.execute(started2["job"]["id"])
    assert c.get(f"{API}/jobs/{started2['job']['id']}").json()["attempts"] == jobs.MAX_ATTEMPTS


def test_engine_errors_fail_immediately_with_a_readable_message(app):
    c = make_user(app)
    dev = c.post(f"{API}/devices", json={"name": "D"}).json()
    sid = c.post(f"{API}/devices/{dev['id']}/sensors", json={"name": "S"}).json()["id"]
    # Two references that are exact pixel duplicates in different containers leave one usable image.
    from sensortrace_engine.synthetic import SyntheticSensor, encode_png

    img = SyntheticSensor(96, (512, 640)).capture(1, flat=True)
    small = SyntheticSensor(96, (256, 256)).capture(2, flat=True)
    c.post(f"{API}/sensors/{sid}/references", files=files([("a.png", encode_png(img)), ("b.png", encode_png(small))]))
    started = c.post(f"{API}/sensors/{sid}/fingerprints").json()
    job = c.get(f"{API}/jobs/{started['job']['id']}").json()
    assert job["status"] == "failed" and job["attempts"] == 1 and "usable reference image" in job["error"]


def test_active_job_limit(app, settings):
    settings.jobs_inline = False
    settings.max_active_jobs_per_user = 1
    c = make_user(app)
    s1, s2 = _sensor_with_refs(c, 97), _sensor_with_refs(c, 98)
    first = c.post(f"{API}/sensors/{s1}/fingerprints")
    assert first.status_code == 202
    r = c.post(f"{API}/sensors/{s2}/fingerprints")
    assert r.status_code == 429 and r.json()["error"]["code"] == "too_many_jobs"
    with session_scope() as db:  # the refused request left no orphan fingerprint row
        assert db.scalar(select(Fingerprint).where(Fingerprint.sensor_id == uuid.UUID(s2))) is None
    c.post(f"{API}/jobs/{first.json()['job']['id']}/cancel")
    _burst_worker()


def test_retention_purge(app):
    from datetime import timedelta

    from app.models import Investigation, utcnow

    c = make_user(app)
    keep = c.post(f"{API}/investigations", json={"title": "keep", "retention_days": 30}).json()
    gone = c.post(f"{API}/investigations", json={"title": "expired", "retention_days": 1}).json()
    assert keep["retention_until"] and gone["retention_until"]
    ev = c.post(f"{API}/evidence", files=files([("e.jpg", jpeg(99, 1))]), data={"investigation_id": gone["id"]}).json()["results"][0]["id"]
    with session_scope() as db:
        db.get(Investigation, gone["id"]).retention_until = utcnow() - timedelta(hours=1)
    out = jobs.purge_expired()
    assert out["investigations"] == 1
    assert c.get(f"{API}/investigations/{gone['id']}").status_code == 404 and c.get(f"{API}/evidence/{ev}").status_code == 404
    assert c.get(f"{API}/investigations/{keep['id']}").status_code == 200
    assert c.patch(f"{API}/investigations/{keep['id']}", json={"retention_days": 0}).json()["retention_until"] is None


# ---------------------------------------------------------------- migrations


def test_migrations_downgrade_and_upgrade_cleanly_and_match_models():
    import psycopg
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext
    from sqlalchemy import create_engine, inspect

    from alembic import command
    from app.config import get_settings
    from app.db import Base
    from tests.conftest import BASE_DB

    name = "sensortrace_migration_test"
    with psycopg.connect(f"{BASE_DB}/postgres", autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {name}")
    s = get_settings()
    original = s.database_url
    s.database_url = original.rsplit("/", 1)[0] + f"/{name}"
    try:
        cfg = alembic_config()
        command.upgrade(cfg, "head")
        eng = create_engine(s.database_url)
        tables = set(inspect(eng).get_table_names())
        assert {"users", "sessions", "devices", "sensors", "fingerprints", "evidence", "analyses", "jobs", "audit_log", "reports"} <= tables
        with eng.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
        assert diff == [], f"models and migrations have drifted: {diff}"
        command.downgrade(cfg, "base")
        assert set(inspect(eng).get_table_names()) <= {"alembic_version"}
        command.upgrade(cfg, "head")
        assert "users" in inspect(eng).get_table_names()
        eng.dispose()
    finally:
        s.database_url = original
        with psycopg.connect(f"{BASE_DB}/postgres", autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")


# ------------------------------------------------------------- API contract


def test_openapi_document_covers_the_public_surface(app, anon):
    spec = anon.get(f"{API}/openapi.json").json()
    paths = spec["paths"]
    required = [
        ("post", "/auth/register"), ("post", "/auth/login"), ("post", "/auth/logout"), ("get", "/auth/me"), ("post", "/auth/tokens"),
        ("get", "/devices"), ("post", "/devices"), ("post", "/devices/{device_id}/sensors"), ("get", "/sensors"),
        ("post", "/sensors/{sensor_id}/references"), ("post", "/sensors/{sensor_id}/fingerprints"), ("get", "/fingerprints/{fingerprint_id}"),
        ("get", "/investigations"), ("post", "/investigations"), ("post", "/evidence"), ("get", "/evidence/{evidence_id}"),
        ("post", "/analyses"), ("get", "/analyses/{analysis_id}"), ("get", "/policies"), ("get", "/jobs"), ("post", "/jobs/{job_id}/cancel"),
        ("post", "/analyses/{analysis_id}/reports"), ("get", "/reports"), ("post", "/account/export"), ("delete", "/account"),
        ("get", "/account/audit"), ("get", "/dashboard"), ("get", "/health"), ("get", "/meta"), ("get", "/files/{token}"),
    ]  # fmt: skip
    for method, path in required:
        assert method in paths[f"{API}{path}"], f"{method.upper()} {path} missing from OpenAPI"
    for path, ops in paths.items():
        for method, op in ops.items():
            assert op.get("tags"), f"{method} {path} has no tag"
            assert op.get("summary") or op.get("description"), f"{method} {path} undocumented"
    assert "ErrorResponse" in spec["components"]["schemas"] and spec["info"]["version"]
    assert anon.get(f"{API}/docs").status_code == 200


def test_error_and_pagination_shapes(user, anon):
    r = user.get(f"{API}/devices/{uuid.uuid4()}")
    assert r.status_code == 404 and set(r.json()) == {"error"} and set(r.json()["error"]) == {"code", "message", "details"}
    r = user.get(f"{API}/devices/not-a-uuid")
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation_error" and r.json()["error"]["details"][0]["field"]
    r = user.post(f"{API}/devices", json={"name": ""})
    assert r.status_code == 422
    assert anon.get(f"{API}/nope").json()["error"]["code"] == "not_found"
    assert user.put(f"{API}/devices").json()["error"]["code"] == "method_not_allowed"
    for i in range(3):
        user.post(f"{API}/investigations", json={"title": f"Inv {i}"})
    page = user.get(f"{API}/investigations", params={"limit": 2, "offset": 1}).json()
    assert set(page) == {"items", "total", "limit", "offset"} and page["total"] == 3 and len(page["items"]) == 2 and page["limit"] == 2
    assert user.get(f"{API}/investigations", params={"limit": 0}).status_code == 422
    assert user.get(f"{API}/investigations", params={"limit": 100000}).status_code == 422


def test_health_and_meta_are_public_and_complete(anon):
    h = anon.get(f"{API}/health")
    assert h.status_code == 200 and h.json() == {"status": "ok", "checks": {"database": True, "redis": True, "storage": True}}
    m = anon.get(f"{API}/meta").json()
    assert m["algorithm_version"].startswith("prnu-") and m["supported_formats"] == ["image/jpeg", "image/png"]
    assert len(m["reference_guidance"]) >= 5 and len(m["limitations"]) >= 5 and m["limits"]["max_upload_bytes"] > 0


def test_policies_endpoint_marks_default_as_uncalibrated(user):
    pols = user.get(f"{API}/policies").json()
    assert pols[0]["policy_id"] == "literature-reference-uncalibrated" and pols[0]["calibrated"] is False
    assert "No error rate" in pols[0]["basis"]


# ------------------------------------------------------------------ storage


def test_local_storage_rejects_traversal(tmp_path):
    from app.storage import LocalStorage

    st = LocalStorage(str(tmp_path))
    st.put("evidence", "u1/a/file.bin", b"data")
    assert st.get("evidence", "u1/a/file.bin") == b"data" and st.exists("evidence", "u1/a/file.bin")
    for bad in ("../x", "u1/../../x", "/etc/passwd", "u1//x", "u1/./x", "u1\\x", "", "u1/x\x00"):
        with pytest.raises(ValueError):
            st.put("evidence", bad, b"x")
    with pytest.raises(ValueError):
        st.put("public", "u1/x", b"x")
    with pytest.raises(KeyError):
        st.get("evidence", "u1/missing")
    st.put("evidence", "u1/b/2.bin", b"2")
    st.put("evidence", "u2/a/1.bin", b"1")
    assert st.delete_prefix("evidence", "u1") == 2 and not st.exists("evidence", "u1/a/file.bin") and st.exists("evidence", "u2/a/1.bin")


def test_s3_storage_roundtrip_against_local_object_store():
    """Runs against the compose object store; skipped when it is not reachable."""
    import socket

    from app.config import Settings
    from app.storage import S3Storage

    port = int(os.environ.get("ST_TEST_S3_PORT", "9100"))
    try:
        socket.create_connection(("127.0.0.1", port), timeout=1).close()
    except OSError:
        pytest.skip("object store not running")
    # Fixed bucket names: every new bucket costs the object store several volumes, so creating
    # fresh ones per run eventually exhausts it. Objects are removed at the end instead.
    prefix = "sensortrace-test"
    st = S3Storage(Settings(storage_backend="s3", s3_endpoint_url=f"http://127.0.0.1:{port}", s3_access_key=os.environ.get("ST_TEST_S3_ACCESS_KEY", "sensortrace"),
                            s3_secret_key=os.environ.get("ST_TEST_S3_SECRET_KEY", "sensortrace-dev-secret"), s3_bucket_evidence=f"{prefix}-evidence",
                            s3_bucket_derived=f"{prefix}-derived", s3_bucket_results=f"{prefix}-results"))  # fmt: skip
    st.ensure_buckets()
    assert st.ready()
    st.put("evidence", "u1/a/x.bin", b"\x00\x01payload", "application/octet-stream")
    st.put("evidence", "u1/b/y.bin", b"y")
    assert st.get("evidence", "u1/a/x.bin") == b"\x00\x01payload" and st.exists("evidence", "u1/a/x.bin")
    with pytest.raises(KeyError):
        st.get("evidence", "u1/missing")
    with pytest.raises(ValueError):
        st.get("evidence", "../escape")
    st.delete("evidence", "u1/a/x.bin")
    assert not st.exists("evidence", "u1/a/x.bin")
    assert st.delete_prefix("evidence", "u1") == 1
    # Buckets are private: an unauthenticated request is refused.
    import urllib.error
    import urllib.request

    st.put("evidence", "u1/private.bin", b"secret")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(f"http://127.0.0.1:{port}/{prefix}-evidence/u1/private.bin", timeout=3)
    assert exc.value.code in (401, 403)
    st.delete_prefix("evidence", "u1")


def test_queue_outage_fails_the_job_instead_of_leaving_it_queued(app, settings, monkeypatch):
    import redis as redis_lib
    from rq import Queue

    settings.jobs_inline = False
    c = make_user(app)
    sid = _sensor_with_refs(c, 100)

    def boom(self, *a, **k):
        raise redis_lib.ConnectionError("down")

    monkeypatch.setattr(Queue, "enqueue", boom)
    r = c.post(f"{API}/sensors/{sid}/fingerprints")
    assert r.status_code == 503 and r.json()["error"]["code"] == "queue_unavailable"
    jobs_list = c.get(f"{API}/jobs").json()["items"]
    assert jobs_list[0]["status"] == "failed" and c.get(f"{API}/jobs", params={"active": True}).json()["total"] == 0
    monkeypatch.undo()
    settings.jobs_inline = True
    assert c.post(f"{API}/sensors/{sid}/fingerprints").status_code == 202  # not blocked by the failed attempt


def test_interrupted_jobs_are_reaped(app, settings):
    """A worker that dies stops refreshing its heartbeat; the reaper then fails the job."""
    from datetime import timedelta

    from rq import Queue

    from app.deps import get_redis
    from app.models import utcnow

    settings.jobs_inline = False
    c = make_user(app)
    sid = _sensor_with_refs(c, 101)
    started = c.post(f"{API}/sensors/{sid}/fingerprints").json()
    jid = started["job"]["id"]
    long_ago = utcnow() - timedelta(minutes=10)
    with session_scope() as db:
        db.get(Job, jid).created_at = long_ago
    assert jobs.reap_interrupted() == 0  # queued, and its message is still waiting

    # A worker takes the job and is alive: heartbeat present.
    Queue(jobs.QUEUE_NAME, connection=get_redis()).empty()
    with session_scope() as db:
        j = db.get(Job, jid)
        j.status, j.started_at = "running", long_ago
    get_redis().set(jobs._heartbeat_key(jid), "1", ex=60)
    assert jobs.reap_interrupted() == 0

    # The worker is killed: the heartbeat expires. Stale entries in the queue library's own
    # registries must not keep the job looking alive.
    get_redis().delete(jobs._heartbeat_key(jid))
    get_redis().zadd(f"rq:scheduled:{jobs.QUEUE_NAME}", {jid: 9999999999})
    try:
        assert jobs.reap_interrupted() == 1
    finally:
        get_redis().zrem(f"rq:scheduled:{jobs.QUEUE_NAME}", jid)
    j = c.get(f"{API}/jobs/{jid}").json()
    assert j["status"] == "failed" and "interrupted" in j["error"]
    assert c.get(f"{API}/fingerprints/{started['fingerprint']['id']}").json()["status"] == "failed"
    settings.jobs_inline = True
    assert c.post(f"{API}/sensors/{sid}/fingerprints").status_code == 202


def test_running_job_writes_and_clears_a_heartbeat(app, settings, monkeypatch):
    from app.deps import get_redis

    settings.jobs_inline = False
    c = make_user(app)
    sid = _sensor_with_refs(c, 104)
    started = c.post(f"{API}/sensors/{sid}/fingerprints").json()
    jid = started["job"]["id"]
    seen = {}
    real = jobs.HANDLERS["fingerprint"]

    def spy(job_id):
        seen["during"] = bool(get_redis().exists(jobs._heartbeat_key(job_id)))
        return real(job_id)

    monkeypatch.setitem(jobs.HANDLERS, "fingerprint", spy)
    _burst_worker()
    assert seen["during"] is True and not get_redis().exists(jobs._heartbeat_key(jid))
    assert c.get(f"{API}/jobs/{jid}").json()["status"] == "succeeded"


def test_http_dispatch_runs_jobs_through_the_signed_internal_endpoint(app, settings, monkeypatch):
    """Serverless mode: the API starts each job by calling its own internal endpoint."""
    from fastapi.testclient import TestClient

    settings.jobs_inline = False
    settings.job_dispatch = "http"
    settings.internal_base_url = "http://testserver"
    internal = TestClient(app)
    calls = []

    def fake_post(url, headers=None, timeout=None):
        calls.append(url)
        return internal.post(url.replace("http://testserver", ""), headers=headers)

    import httpx

    monkeypatch.setattr(httpx, "post", fake_post)
    c = make_user(app)
    sid = _sensor_with_refs(c, 102)
    started = c.post(f"{API}/sensors/{sid}/fingerprints")
    assert started.status_code == 202 and len(calls) == 1 and "/internal/jobs/" in calls[0]
    jid = started.json()["job"]["id"]
    assert c.get(f"{API}/jobs/{jid}").json()["status"] == "succeeded"
    assert c.get(f"{API}/fingerprints/{started.json()['fingerprint']['id']}").json()["status"] == "ready"
    # The internal endpoint refuses callers without the per-job signature, and other jobs' signatures.
    assert internal.post(f"{API}/internal/jobs/{jid}/run").status_code == 404
    assert internal.post(f"{API}/internal/jobs/{jid}/run", headers={"X-ST-Internal": "0" * 64}).status_code == 404
    assert internal.post(f"{API}/internal/jobs/{uuid.uuid4()}/run", headers={"X-ST-Internal": jobs.internal_signature(jid)}).status_code == 404
    assert c.post(f"{API}/internal/jobs/{jid}/run").status_code == 404  # a signed-in user is not enough
    assert internal.get(f"{API}/internal/maintenance").status_code == 404
    assert "/internal/" not in str(internal.get(f"{API}/openapi.json").json()["paths"].keys())


def test_http_dispatch_reaps_jobs_that_outlived_their_invocation(app, settings, monkeypatch):
    from datetime import timedelta

    import httpx

    from app.models import utcnow

    settings.jobs_inline = False
    settings.job_dispatch = "http"
    settings.internal_base_url = "http://testserver"
    monkeypatch.setattr(httpx, "post", lambda *a, **k: None)  # the invocation never reports back
    c = make_user(app)
    sid = _sensor_with_refs(c, 103)
    jid = c.post(f"{API}/sensors/{sid}/fingerprints").json()["job"]["id"]
    assert c.get(f"{API}/jobs/{jid}").json()["status"] == "queued"
    with session_scope() as db:
        j = db.get(Job, jid)
        j.status, j.started_at = "running", utcnow() - timedelta(seconds=settings.job_timeout_seconds + 120)
    j = c.get(f"{API}/jobs/{jid}").json()
    assert j["status"] == "failed" and "time limit" in j["error"]

    # If the request cannot be sent at all, the job fails immediately.
    def down(*a, **k):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(httpx, "post", down)
    r = c.post(f"{API}/sensors/{sid}/fingerprints")
    assert r.status_code == 503 and r.json()["error"]["code"] == "queue_unavailable"


def test_first_account_only_registration(anon, settings):
    from sqlalchemy import func, select

    from app.models import User

    settings.allow_registration = False
    settings.allow_first_account = True
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(User)) > 0
    r = anon.post(f"{API}/auth/register", json={"email": "late@e2e-sensortrace.dev", "password": "correct-horse-battery-staple"})
    assert r.status_code == 403 and anon.get(f"{API}/meta").json()["registration_open"] is False


def test_platform_connection_variables_are_accepted(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("ST_DATABASE_URL", raising=False)
    monkeypatch.delenv("ST_REDIS_URL", raising=False)
    monkeypatch.setenv("DATABASE_URL", "postgres://u:p@host/db?sslmode=require")
    monkeypatch.setenv("KV_URL", "rediss://default:x@host:6379")
    monkeypatch.setenv("VERCEL_PROJECT_PRODUCTION_URL", "sensortrace.example.app")
    s = Settings()
    assert s.database_url == "postgresql+psycopg://u:p@host/db?sslmode=require"
    assert s.redis_url == "rediss://default:x@host:6379" and s.internal_base_url == "https://sensortrace.example.app"


def test_hosted_deployments_refuse_the_published_secret(monkeypatch):
    """A preview without its own ST_ variables must not start with the secret printed in the source."""
    import pytest

    from app.config import DEV_SECRET, Settings

    monkeypatch.setenv("VERCEL", "1")
    with pytest.raises(ValueError, match="ST_SECRET_KEY"):
        Settings(environment="development", secret_key=DEV_SECRET)
    assert Settings(environment="development", secret_key="x" * 40).secret_key == "x" * 40


def test_bucket_creation_tolerates_a_concurrent_creator():
    """Services that start together race to create the buckets; the loser must not crash."""
    from botocore.exceptions import ClientError

    from app.storage import S3Storage

    calls = []

    class Client:
        def head_bucket(self, Bucket):
            raise ClientError({"Error": {"Code": "404"}}, "HeadBucket")

        def create_bucket(self, Bucket):
            calls.append(Bucket)
            raise ClientError({"Error": {"Code": "BucketAlreadyExists"}}, "CreateBucket")

        def put_public_access_block(self, **kw):
            pass

    st = S3Storage.__new__(S3Storage)
    st._buckets = {"evidence": "e", "derived": "d", "results": "r"}
    st._c = Client()
    st.ensure_buckets()
    assert calls == ["e", "d", "r"]

    class Denied(Client):
        def create_bucket(self, Bucket):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "CreateBucket")

    st._c = Denied()
    with pytest.raises(ClientError):
        st.ensure_buckets()


def test_audit_retention_clears_old_addresses_and_ownerless_records(app, settings):
    """F-19: old source addresses are cleared and old failed sign-ins for unknown addresses removed."""
    from datetime import timedelta

    from app.models import AuditLog, utcnow

    settings.audit_address_retention_days = 90
    c = make_user(app)
    uid = uuid.UUID(c.user_id)
    old, recent = utcnow() - timedelta(days=91), utcnow() - timedelta(days=89)
    with session_scope() as db:
        rows = [
            AuditLog(user_id=uid, action="auth.login", ip="203.0.113.7", created_at=old),
            AuditLog(user_id=uid, action="auth.login", ip="203.0.113.8", created_at=recent),
            AuditLog(user_id=None, action="auth.login_failed", ip="203.0.113.9", created_at=old),
            AuditLog(user_id=None, action="auth.login_failed", ip="203.0.113.10", created_at=recent),
            AuditLog(user_id=None, action="account.deleted", ip=None, created_at=old),
        ]
        db.add_all(rows)
        db.flush()
        ids = [r.id for r in rows]
    jobs.purge_expired()
    with session_scope() as db:
        left = {r.id: r for r in db.scalars(select(AuditLog).where(AuditLog.id.in_(ids)))}
    assert left[ids[0]].ip is None, "an old address was kept"
    assert left[ids[1]].ip == "203.0.113.8", "a recent address was cleared"
    assert ids[2] not in left, "an old failed sign-in with no owner was kept"
    assert left[ids[3]].ip == "203.0.113.10"
    assert ids[4] in left, "the anonymous account-deletion record was removed"
