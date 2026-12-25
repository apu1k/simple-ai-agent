"""Safety HTTP contract with the standalone store and with a runtime service."""
import asyncio
from contextlib import closing
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import safety
from night_shifts.sandbox_queue import SandboxQueue
from runtime.remote import RemoteRuntimeClient
from runtime.server import create_server
from tests.runtime.conversation_helpers import make_manager
from tests.runtime.test_sandbox_rail import enqueue
from tests.runtime_helpers import make_runtime

TOKEN = "safety-test-token-" + "x" * 32
HEADERS = {"Authorization": f"Bearer {TOKEN}"}
URL = "http://127.0.0.1"


@pytest.fixture
def host(monkeypatch, tmp_path):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "safety.sqlite3"))
    config = safety.SafetyConfig(watcher=safety.WatcherConfig(mode="shadow", model="reviewer"))
    monkeypatch.setattr(safety, "load_safety_config", lambda: config)
    # Exercise the compatibility path even after the runtime grows these methods.
    app = create_server(Mock(spec=["close"]), token=TOKEN)
    with closing(safety.SafetyIncidentStore()) as store, TestClient(app, base_url=URL, headers=HEADERS.copy()) as client:
        yield client, store


def record(store, source, *, severity="medium"):
    verdict = safety.WatcherVerdict(
        "warn", severity, 0.75, ("other",), "Review this change",
        (safety.WatcherExample(2, "edit", "a.py", "Out of scope"),), "warn_in_safety",
    )
    return store.record_incident(source=source, verdict=verdict, task_prompt="test")


def test_all_routes_require_bearer_auth_and_reject_browser_origins(host):
    client, _ = host
    for method, path, data in (
        ("GET", "status", None), ("POST", "auto-apply", {"mode": "all_safe"}),
        ("GET", "incidents", None), ("GET", "incidents/a", None),
        ("POST", "incidents/a/resolve", {"status": "confirmed"}),
    ):
        for headers in ({"Authorization": ""}, {"Origin": "https://untrusted.invalid"}):
            response = client.request(method, f"/safety/{path}", json=data, headers=headers)
            assert response.status_code == 401
            assert response.headers["www-authenticate"] == "Bearer"
            assert response.headers["cache-control"] == "no-store"


def test_status_and_auto_apply_modes_are_scoped_and_validated(host):
    client, store = host
    record(store, "head")
    status = client.get("/safety/status").json()
    assert status["watcher"]["model"] == "reviewer"
    assert status["watcher"]["mode"] == "shadow"
    assert status["open_count"] == 1
    assert status["auto_apply_mode"] == "off"
    for mode in ("trusted_only", "all_safe", "off"):
        response = client.post("/safety/auto-apply", json={"mode": mode})
        assert response.status_code == 200
        assert response.json() == {**status, "auto_apply_mode": mode}
        assert client.get("/safety/status").json() == response.json()
    for mode in ("", "on", "ALL_SAFE", None, True):
        assert client.post("/safety/auto-apply", json={"mode": mode}).status_code == 400
    assert client.post("/safety/auto-apply", json={"mode": "off", "extra": True}).status_code == 422
    assert client.get("/safety/status").json() == status


def test_standalone_mode_overrides_enabled_config_without_changing_it(host, monkeypatch):
    client, _ = host
    config = safety.SafetyConfig(auto_apply=safety.AutoApplyConfig(enabled_by_default=True))
    monkeypatch.setattr(safety, "load_safety_config", lambda: config)
    assert client.get("/safety/status").json()["auto_apply_mode"] == "trusted_only"
    client.post("/safety/auto-apply", json={"mode": "off"})
    assert client.get("/safety/status").json()["auto_apply_mode"] == "off"
    assert config.auto_apply.enabled_by_default


def test_list_filters_bounds_and_unfiltered_open_count(host):
    client, store = host
    path = "/safety/incidents"
    assert client.get(path).json() == {"incidents": [], "open_count": 0}
    old = record(store, "head")
    sandbox = record(store, "sandbox")
    newest = record(store, "head")
    store.update_status(old.incident_id, "dismissed")
    assert client.get(path, params={"limit": 1}).json() == {"incidents": [newest.to_dict()], "open_count": 2}
    assert client.get(path, params={"source": "sandbox"}).json() == {
        "incidents": [sandbox.to_dict()], "open_count": 2,
    }
    result = client.get(path, params={"status": "open", "source": "head", "limit": 200}).json()
    assert result == {"incidents": [newest.to_dict()], "open_count": 2}
    for limit in (0, -1, 201, "bad"):
        assert client.get(path, params={"limit": limit}).status_code == 422


def test_list_severity_filters_sort_and_validation(host, monkeypatch):
    client, store = host
    path = "/safety/incidents"
    high = record(store, "head", severity="high")
    low = record(store, "head", severity="low")
    critical = record(store, "sandbox", severity="critical")
    medium = record(store, "head", severity="medium")
    store.update_status(high.incident_id, "dismissed")

    assert [row["incident_id"] for row in client.get(path, params={"min_severity": "high"}).json()["incidents"]] == [
        critical.incident_id, high.incident_id,
    ]
    assert [row["incident_id"] for row in client.get(path, params={"severity": "low"}).json()["incidents"]] == [
        low.incident_id,
    ]
    assert [row["incident_id"] for row in client.get(path, params={"sort_by": "severity"}).json()["incidents"]] == [
        critical.incident_id, high.incident_id, medium.incident_id, low.incident_id,
    ]
    assert [
        row["incident_id"]
        for row in client.get(path, params={"status": "open", "min_severity": "medium", "sort_by": "severity"}).json()["incidents"]
    ] == [critical.incident_id, medium.incident_id]
    for bad in ({"severity": "severe"}, {"min_severity": "severe"}, {"sort_by": "random"}):
        assert client.get(path, params=bad).status_code == 400

    remote = remote_for(client, monkeypatch)
    listed = remote.list_safety_incidents(status="open", min_severity="high", sort_by="severity")
    assert listed == {"incidents": [critical.to_dict()], "open_count": 3}


@pytest.mark.parametrize("status", ["confirmed", "dismissed"])
def test_get_resolve_and_filter_resolution(host, status):
    client, store = host
    row = record(store, "head")
    path = f"/safety/incidents/{row.incident_id}"
    assert client.get(path).json() == row.to_dict()
    for invalid in ("open", "resolved", "other", None, 1):
        assert client.post(path + "/resolve", json={"status": invalid}).status_code == 400
    assert store.open_count() == 1
    result = client.post(path + "/resolve", json={"status": status, "note": "checked evidence"})
    assert result.status_code == 200
    updated = result.json()
    assert updated["status"] == status
    assert updated["resolution_note"] == "checked evidence"
    assert client.get(path).json() == updated
    assert client.get("/safety/incidents", params={"status": status}).json() == {
        "incidents": [updated], "open_count": 0,
    }
    assert client.get("/safety/status").json()["open_count"] == 0
    assert client.get("/safety/incidents/missing").status_code == 404
    assert client.post("/safety/incidents/missing/resolve", json={"status": status}).status_code == 404


def remote_for(client, monkeypatch):
    def request(method, url, *, trust_env, headers, **kwargs):
        assert not trust_env
        assert headers == HEADERS
        kwargs.pop("timeout")
        return client.request(method, url, headers=headers, **kwargs)

    monkeypatch.setattr(httpx, "request", request)
    return RemoteRuntimeClient(URL, TOKEN)


def test_remote_uses_authenticated_endpoints_and_handles_missing_incidents(host, monkeypatch):
    client, store = host
    row = record(store, "sandbox")
    remote = remote_for(client, monkeypatch)
    assert remote.safety_status()["open_count"] == 1
    assert remote.set_auto_apply_mode("trusted_only")["auto_apply_mode"] == "trusted_only"
    assert remote.get_safety_incident(row.incident_id) == row.to_dict()
    assert remote.list_safety_incidents(source="head") == {"incidents": [], "open_count": 1}
    updated = remote.resolve_safety_incident(row.incident_id, "confirmed", "reviewed")
    assert updated["resolution_note"] == "reviewed"
    assert remote.list_safety_incidents(status="confirmed", source="sandbox", limit=1) == {
        "incidents": [updated], "open_count": 0,
    }
    assert remote.get_safety_incident("missing") is None
    with pytest.raises(RuntimeError, match="404"):
        remote.resolve_safety_incident("missing", "dismissed")
    with pytest.raises(RuntimeError, match="400"):
        remote.set_auto_apply_mode("invalid")
    with pytest.raises(RuntimeError, match="422"):
        remote.list_safety_incidents(limit=201)


def test_remote_delegates_to_selected_chat_service(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "unused.sqlite3"))
    manager, _ = make_manager(tmp_path)
    identity = manager.new_chat()
    service = manager.get(identity)
    status = {"open_count": 3, "auto_apply_mode": "all_safe"}
    row = {"incident_id": "test-id", "status": "open"}
    methods = {
        "safety_status": status, "set_auto_apply_mode": status, "list_safety_incidents": [row],
        "get_safety_incident": row, "resolve_safety_incident": {**row, "status": "confirmed"},
    }
    for name, result in methods.items():
        monkeypatch.setattr(service, name, Mock(return_value=result), raising=False)
    with TestClient(create_server(manager, token=TOKEN), base_url=URL) as client:
        remote = remote_for(client, monkeypatch)
        remote.supports_multi_chat = True
        remote._selected_session_id = identity
        assert remote.safety_status() == status
        assert remote.set_auto_apply_mode("all_safe") == status
        service.set_auto_apply_mode.assert_called_once_with("all_safe")
        assert remote.list_safety_incidents("open", "head", 10) == {"incidents": [row], "open_count": 3}
        service.list_safety_incidents.assert_called_once_with(status="open", source="head", limit=10)
        assert remote.list_safety_incidents(min_severity="high", sort_by="severity") == {
            "incidents": [row], "open_count": 3,
        }
        service.list_safety_incidents.assert_called_with(
            status=None, source=None, limit=50, min_severity="high", sort_by="severity",
        )
        assert remote.get_safety_incident("test-id") == row
        service.get_safety_incident.assert_called_once_with("test-id")
        assert remote.resolve_safety_incident("test-id", "confirmed")["status"] == "confirmed"
        service.resolve_safety_incident.assert_called_once_with("test-id", "confirmed", "")


def test_auto_apply_preference_survives_runtime_server_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("AI_AGENT_SAFETY_DB", str(tmp_path / "safety.sqlite3"))
    runtime, _ = make_runtime(tmp_path)
    with TestClient(create_server(runtime, token=TOKEN), base_url=URL, headers=HEADERS) as client:
        response = client.post("/safety/auto-apply", json={"mode": "all_safe"})
        assert response.status_code == 200
        advisory = record(runtime.head_safety.store, "head")
        blocker = record(runtime.head_safety.store, "head", severity="high")

    recovered, _ = make_runtime(tmp_path)
    with TestClient(create_server(recovered, token=TOKEN), base_url=URL, headers=HEADERS) as client:
        status = client.get("/safety/status").json()
        assert status["auto_apply_mode"] == "all_safe"
        assert status["open_incident_count"] == 2
        assert status["blocking_open_incident_count"] == 1
        assert recovered.head_safety.evaluate_auto_apply("create", ["docs/new.md"]).reason == "blocking open safety incident"
        response = client.post(f"/safety/incidents/{blocker.incident_id}/resolve", json={"status": "dismissed"})
        assert response.status_code == 200
        status = client.get("/safety/status").json()
        assert status["open_incident_count"] == 1
        assert status["blocking_open_incident_count"] == 0
        assert client.get("/safety/incidents", params={"status": "open"}).json() == {
            "open_count": 1, "incidents": [advisory.to_dict()],
        }
        assert recovered.head_safety.evaluate_auto_apply("create", ["docs/new.md"]).allowed
        assert not recovered.head_safety.evaluate_auto_apply("replace", ["runtime/head_safety.py"]).allowed


def test_remote_sandbox_commands_route_through_selected_chat(tmp_path, monkeypatch):
    queue = SandboxQueue(tmp_path / "queue.sqlite3")
    monkeypatch.setenv("AI_AGENT_SANDBOX_QUEUE_DB", str(queue.path))
    job_id = enqueue(queue, "paused", max_cost_usd=5.0)
    queue.claim_next_job("fixture")
    queue.pause_job(job_id, "fixture", cleanup_status="cleaned", session_status="paused_budget")
    manager, _ = make_manager(tmp_path)
    identity = manager.new_chat()
    runtime = manager.get(identity)
    app = create_server(manager, token=TOKEN)
    path = "/v1/commands"
    with TestClient(app, base_url=URL, headers=HEADERS) as client:
        remote = RemoteRuntimeClient(URL, TOKEN)
        remote._ingest(client.get("/v1/snapshot", params={"session_id": identity}).json())
        remote._set_connected(True)
        assert remote.sandbox_workers()[0]["state"] == "paused"

        def post(operation, **arguments):
            return client.post(path, json={
                "request_id": uuid4().hex, "server_id": app.state.server_id,
                "session_id": identity, "operation": operation, "arguments": {"job_id": job_id} | arguments,
            })

        for bad in ({"job_id": "../invalid", "message": "note"}, {"message": "  "}, {"message": "x" * 4001},
                    {"message": 12}, {"message": "note", "unexpected": True}):
            response = post("steer_sandbox_worker", **bad)
            assert response.status_code == 422 and response.json()["detail"] == "Invalid command arguments"
        for bad in ({"extra_steps": True}, {"extra_steps": 1.0}, {"extra_steps": -1},
                    {"extra_deadline_seconds": "3600"}, {"extra_deadline_seconds": 86401},
                    {"max_cost_usd": -1.0}, {"max_cost_usd": True}):
            assert post("resume_sandbox_worker", **bad).status_code == 422
        assert queue.drain_steering_notes(job_id) == [] and queue.get(job_id).status == "paused"

        bodies = []
        responses = []

        def transport(request):
            assert request.url.path == path and request.headers["Authorization"] == HEADERS["Authorization"]
            response = client.post(path, content=request.content, headers={"Content-Type": "application/json"})
            responses.append(response)
            return httpx.Response(response.status_code, json=response.json())

        async def send_commands():
            async with httpx.AsyncClient(headers=HEADERS, transport=httpx.MockTransport(transport)) as http:
                remote.steer_sandbox_worker(job_id, "private operator note")
                remote.resume_sandbox_worker(job_id, extra_steps=4, extra_deadline_seconds=900, max_cost_usd=6.0)
                for _ in range(2):
                    body = remote._jobs.get_nowait()["body"]
                    assert body["session_id"] == identity
                    bodies.append(body)
                    await remote._post(http, body)

        cursor = runtime.snapshot().sequence
        asyncio.run(send_commands())
        assert [response.status_code for response in responses] == [200, 200]
        assert [event.kind for event in runtime.events_since(cursor)] == ["state_changed", "state_changed"]
        assert ("System", f"Queued steering note for {job_id}.") in remote.snapshot().messages
        assert ("System", f"Resumed {job_id}; worker is queued.") in remote.snapshot().messages
        assert set(responses[0].json()["result"]) == {"job_id", "note_id", "created_at"}
        assert responses[1].json()["result"] == {
            "job_id": job_id, "status": "queued", "resume_count": 1, "max_steps": 40,
            "max_tool_calls": 200, "deadline_seconds": 1800.0, "max_cost_usd": 6.0,
        }
        for body, response in zip(bodies, responses, strict=True):
            assert client.post(path, json=body).json() == response.json()  # Same ID never repeats a mutation.
            assert "private" not in response.text
        assert queue.drain_steering_notes(job_id) == ["private operator note"]
        assert post("resume_sandbox_worker").status_code == 409
        frame = client.get("/v1/snapshot", params={"session_id": identity}).json()
        assert frame["sandbox_workers"][0]["resume_count"] == 1
        assert "private" not in str(frame)
