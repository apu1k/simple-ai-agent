"""Authenticated multi-conversation host. Start with python -m runtime.server."""
from __future__ import annotations

import argparse
import asyncio
import hmac
import json
import os
from collections import OrderedDict
from contextlib import asynccontextmanager, closing
from dataclasses import asdict
from threading import RLock
from typing import Annotated, Any, Literal
from uuid import uuid4

from fastapi import (
    Depends,
    FastAPI,
    HTTPException,
    Query,
    Request,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

import safety
from night_shifts.sandbox_queue import SandboxQueueError
from runtime.conversations import ConversationManager
from runtime.service import AgentRuntime, RuntimeBusyError
from runtime.wire import API_VERSION, public_frame, public_providers


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class MessageArgs(Arguments):
    text: str = Field(min_length=1, max_length=200_000)


class NewChatArgs(Arguments):
    title: str = Field(default="", max_length=500)


class SessionArgs(Arguments):
    session_id: str = Field(pattern=r"^[a-f0-9]{32}$")


class DirectoryArgs(Arguments):
    path: str = Field(min_length=1, max_length=32768)


class ModelArgs(Arguments):
    provider_key: str = Field(min_length=1, max_length=128)
    model: str = Field(min_length=1, max_length=500)


class SettingArgs(Arguments):
    key: Literal[
        "include_diff", "openai_flex", "openai_reasoning_effort", "anthropic_reasoning_effort",
        "gemini_thinking_level",
    ]
    value: bool | Literal["model", "none", "minimal", "low", "medium", "high", "xhigh", "max"] | None


class DesktopElevationArgs(Arguments):
    enabled: bool


class AutoApplyArgs(Arguments):
    mode: str

    @field_validator("mode", mode="before")
    @classmethod
    def validate_mode(cls, value: object) -> object:
        if value not in ("off", "trusted_only", "all_safe"):
            raise HTTPException(400, "Expected mode off, trusted_only or all_safe")
        return value


class ResolveIncidentArgs(Arguments):
    status: str
    note: str = Field(default="", max_length=200_000)

    @field_validator("status", mode="before")
    @classmethod
    def validate_status(cls, value: object) -> object:
        if value not in ("dismissed", "confirmed"):
            raise HTTPException(400, "Expected status dismissed or confirmed")
        return value


class DecisionArgs(Arguments):
    identity: int = Field(gt=0)
    accept: bool
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")


class DismissSandboxArgs(Arguments):
    job_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(default=None, max_length=64)


class SandboxJobArgs(Arguments):
    job_id: str = Field(pattern=r"^sbx-[0-9a-f]{32}$")


class SteerSandboxArgs(SandboxJobArgs):
    message: str = Field(min_length=1, max_length=4000)

    @field_validator("message")
    @classmethod
    def validate_message(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Steering message must be nonempty")
        value.encode("utf-8")  # Reject unpaired surrogates before dispatch.
        return value


class ResumeSandboxArgs(SandboxJobArgs):
    extra_steps: int = Field(default=0, ge=0, le=2400)
    extra_tool_calls: int = Field(default=0, ge=0, le=10000)
    extra_deadline_seconds: float = Field(default=0.0, ge=0, le=86400, allow_inf_nan=False)
    max_cost_usd: float | None = Field(default=None, ge=0, le=1000, allow_inf_nan=False)


ARGUMENTS: dict[str, type[Arguments]] = {
    "submit": MessageArgs, "new_chat": NewChatArgs, "reset_context": Arguments,
    "reload_context": Arguments, "compact_context": Arguments,
    "load_chat": SessionArgs, "change_directory": DirectoryArgs,
    "switch_model": ModelArgs, "set_model_setting": SettingArgs,
    "decide_pending": DecisionArgs, "set_desktop_elevation": DesktopElevationArgs,
    "dismiss_sandbox_workers": DismissSandboxArgs,
    "steer_sandbox_worker": SteerSandboxArgs, "resume_sandbox_worker": ResumeSandboxArgs,
}


class CommandRequest(Arguments):
    request_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    server_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    session_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    operation: Literal["submit", "new_chat", "reset_context", "reload_context", "compact_context",
                       "load_chat", "change_directory", "switch_model", "set_model_setting",
                       "decide_pending", "set_desktop_elevation", "dismiss_sandbox_workers",
                       "steer_sandbox_worker", "resume_sandbox_worker"]
    arguments: dict[str, Any] = Field(default_factory=dict)


class RestartRequest(Arguments):
    server_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    sequence: int = Field(ge=0)


class CommandLedger:
    """Never evict an accepted ID and then accidentally execute it twice."""

    def __init__(self, runtime: AgentRuntime | ConversationManager, server_id: str, capacity: int = 10_000):
        self.runtime, self.server_id, self.capacity = runtime, server_id, capacity
        self._lock = RLock()
        self._results: OrderedDict[str, tuple[str, int, dict[str, Any]]] = OrderedDict()

    def execute(self, command: CommandRequest) -> tuple[int, dict[str, Any]]:
        if command.server_id != self.server_id:
            return 409, {"detail": "Server restarted; refresh state and review before retrying"}
        fingerprint = json.dumps([command.session_id, command.operation, command.arguments], sort_keys=True)
        with self._lock:
            previous = self._results.get(command.request_id)
            if previous:
                old_fingerprint, status, body = previous
                if old_fingerprint != fingerprint:
                    return 409, {"detail": "Request ID already belongs to a different command"}
                return status, body
            if len(self._results) >= self.capacity:
                return 503, {"detail": "Request ledger full; restart the idle server before sending new commands"}
            try:
                arguments = ARGUMENTS[command.operation].model_validate(command.arguments).model_dump()
                if isinstance(self.runtime, ConversationManager):
                    if command.session_id is None:
                        raise ValueError("An explicit chat ID is required")
                    result = self.runtime.execute(command.session_id, command.operation, arguments)
                elif command.operation == "decide_pending":
                    result = self.runtime.decide_file_pending(**arguments)
                else:
                    result = getattr(self.runtime, command.operation)(**arguments)
                status, body = 200, {"result": result, "server_id": self.server_id}
                if isinstance(self.runtime, ConversationManager):
                    body["session_id"] = command.session_id
            except ValidationError:
                status, body = 422, {"detail": "Invalid command arguments"}
            except RuntimeBusyError:
                status, body = 409, {"detail": "This chat is busy or the backend parallel-run limit was reached"}
            except PermissionError:
                detail = ('An unlocked Windows approval desktop is required on the host'
                          if command.operation == 'set_desktop_elevation' else 'Operation is not permitted on this host')
                status, body = 403, {"detail": detail}
            except SandboxQueueError as exc:
                status, body = 409, {"detail": str(exc)}
            except (ValueError, KeyError):
                status, body = 409, {"detail": "Command rejected; refresh state and review its arguments"}
            except Exception:  # noqa: BLE001
                # Partial effects are possible: cache failure without retrying it.
                status, body = 500, {"detail": "Command failed; outcome may be unknown. Inspect state before retrying"}
            self._results[command.request_id] = fingerprint, status, body
            return status, body


class StandaloneSafety:
    """Store-backed compatibility for runtimes without the safety methods.

    The mode override is in memory only. This adapter never applies edits.
    """

    def __init__(self) -> None:
        self._mode: str | None = None
        self._lock = RLock()

    def safety_status(self) -> dict:
        with self._lock, closing(safety.SafetyIncidentStore()) as store:
            config = safety.load_safety_config()
            default = "trusted_only" if config.auto_apply.enabled_by_default else "off"
            return {
                "watcher": asdict(config.watcher),
                "auto_apply_mode": self._mode or default,
                "open_count": store.open_count(),
                "standalone": True,
            }

    def set_auto_apply_mode(self, mode: str) -> dict:
        with self._lock:
            status = self.safety_status()
            self._mode = mode
            return {**status, "auto_apply_mode": mode}

    @staticmethod
    def _incident(incident: safety.SafetyIncident) -> dict:
        # The original store calls the confirmed terminal state "resolved".
        data = incident.to_dict()
        if data["status"] == "resolved":
            data["status"] = "confirmed"
        return data

    def list_safety_incidents(
        self,
        status: str | None = None,
        source: str | None = None,
        limit: int = 50,
        *,
        severity: str | None = None,
        min_severity: str | None = None,
        sort_by: str = "newest",
    ) -> list[dict]:
        with closing(safety.SafetyIncidentStore()) as store:
            rows = store.list_incidents(
                status="resolved" if status == "confirmed" else status,
                source=source,
                limit=limit,
                severity=severity,
                min_severity=min_severity,
                sort_by=sort_by,
            )
            return [self._incident(row) for row in rows]

    def get_safety_incident(self, incident_id: str) -> dict | None:
        with closing(safety.SafetyIncidentStore()) as store:
            row = store.get(incident_id)
            return self._incident(row) if row else None

    def resolve_safety_incident(self, incident_id: str, status: str, note: str = "") -> dict | None:
        with closing(safety.SafetyIncidentStore()) as store:
            try:
                row = store.update_status(incident_id, "resolved" if status == "confirmed" else "dismissed", note)
            except KeyError:
                return None
            return self._incident(row)


def create_server(
    runtime: AgentRuntime | ConversationManager, *, token: str, allowed_hosts: list[str] | None = None,
    ledger_capacity: int = 10_000,
) -> FastAPI:
    if len(token) < 32 or token.strip() != token or not token.isascii():
        raise ValueError("AI_AGENT_TOKEN must be an ASCII token of at least 32 characters")
    multi_chat = isinstance(runtime, ConversationManager)
    if isinstance(runtime, AgentRuntime):
        runtime.disable_privileged_operations()
    server_id = uuid4().hex
    ledger = CommandLedger(runtime, server_id, ledger_capacity)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await asyncio.to_thread(runtime.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.server_id = server_id
    app.add_middleware(
        TrustedHostMiddleware,
        allowed_hosts=allowed_hosts or ["localhost", "127.0.0.1", "[::1]"],
    )

    def authorized(headers: Any) -> bool:
        value = headers.get("authorization", "")
        return not headers.get("origin") and hmac.compare_digest(
            value.encode("utf-8"), f"Bearer {token}".encode("ascii"),
        )

    def authenticate(request: Request) -> None:
        if not authorized(request.headers):
            raise HTTPException(401, "Authentication required", headers={"WWW-Authenticate": "Bearer"})

    @app.middleware("http")
    async def private_responses(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def selected_runtime(session_id: str | None = None) -> AgentRuntime:
        if isinstance(runtime, ConversationManager):
            return runtime.get(session_id or runtime.default_chat_id)
        return runtime

    def conversation_frame(session_id: str | None = None, cursor: int | None = None,
                           selection: int = 0):
        selected = selected_runtime(session_id)
        frame = public_frame(selected, server_id, cursor)
        if isinstance(runtime, ConversationManager):
            frame.update(multi_chat=True, session_id=selected.state.chat_session_id,
                         selection=selection, activity=runtime.activity())
        return frame

    @app.get("/v1/health", dependencies=[Depends(authenticate)])
    def health():
        closed = (runtime.maintenance_status()["closed"] if isinstance(runtime, ConversationManager)
                  else runtime.snapshot().closed)
        return {"version": API_VERSION, "server_id": server_id, "closed": closed}

    def local_maintenance(request: Request) -> None:
        authenticate(request)
        if request.client is None or request.client.host not in {"127.0.0.1", "::1"}:
            raise HTTPException(403, "Maintenance requires a direct loopback connection")

    @app.get("/v1/maintenance", dependencies=[Depends(local_maintenance)])
    def maintenance_status():
        if isinstance(runtime, ConversationManager):
            return {"version": API_VERSION, "server_id": server_id, "process_id": os.getpid(),
                    **runtime.maintenance_status()}
        with runtime._condition:
            current = runtime.snapshot()
            return {"version": API_VERSION, "server_id": server_id, "process_id": os.getpid(),
                    "sequence": current.sequence, "processing": current.processing,
                    "pending_count": len(runtime.pending()), "closed": current.closed,
                    "durable_state": runtime._store is not None}

    @app.post("/v1/maintenance/drain", dependencies=[Depends(local_maintenance)])
    def drain_for_restart(request: RestartRequest):
        if request.server_id != server_id:
            raise HTTPException(409, "Server changed; review before restarting")
        try:
            runtime.prepare_restart(request.sequence)
        except (RuntimeBusyError, ValueError):
            raise HTTPException(409, "Runtime is busy or changed; review before restarting") from None
        return {"server_id": server_id, "closed": True}

    @app.get("/v1/snapshot", dependencies=[Depends(authenticate)])
    def snapshot(session_id: str | None = Query(default=None, pattern=r"^[a-f0-9]{32}$")):
        try:
            return conversation_frame(session_id)
        except (ValueError, KeyError):
            raise HTTPException(404, "Unknown chat") from None

    standalone: dict[str | None, StandaloneSafety] = {}

    def safety_service(session_id: str | None = Query(default=None, pattern=r"^[a-f0-9]{32}$")):
        try:
            service = selected_runtime(session_id)
        except (ValueError, KeyError):
            raise HTTPException(404, "Unknown chat") from None
        if hasattr(service, "safety_status"):
            return service
        identity = (session_id or runtime.default_chat_id) if multi_chat else None
        return standalone.setdefault(identity, StandaloneSafety())

    safety_dependency = Depends(safety_service)

    @app.get("/safety/status", dependencies=[Depends(authenticate)])
    def safety_status(service=safety_dependency):
        return service.safety_status()

    @app.post("/safety/auto-apply", dependencies=[Depends(authenticate)])
    def auto_apply(request: AutoApplyArgs, service=safety_dependency):
        return service.set_auto_apply_mode(request.mode)

    @app.get("/safety/incidents", dependencies=[Depends(authenticate)])
    def incidents(
        status: str | None = None,
        source: str | None = None,
        limit: int = Query(default=50, ge=1, le=200),
        severity: str | None = None,
        min_severity: str | None = None,
        sort_by: str | None = None,
        service=safety_dependency,
    ):
        valid_severities = ("none", "low", "medium", "high", "critical")
        if severity is not None and severity not in valid_severities:
            raise HTTPException(400, "Invalid severity filter")
        if min_severity is not None and min_severity not in valid_severities:
            raise HTTPException(400, "Invalid minimum severity filter")
        if sort_by is not None and sort_by not in ("newest", "severity"):
            raise HTTPException(400, "Invalid sort order")
        extra: dict[str, str] = {}
        if severity is not None:
            extra["severity"] = severity
        if min_severity is not None:
            extra["min_severity"] = min_severity
        if sort_by is not None and sort_by != "newest":
            extra["sort_by"] = sort_by
        rows = service.list_safety_incidents(status=status, source=source, limit=limit, **extra)
        current = service.safety_status()
        count = current.get("open_count", current.get("open_incidents", current.get("open_incident_count")))
        if not isinstance(count, int):
            raise HTTPException(500, "Safety incident count unavailable")
        return {"incidents": rows, "open_count": count}

    @app.get("/safety/incidents/{incident_id}", dependencies=[Depends(authenticate)])
    def incident(incident_id: str, service=safety_dependency):
        result = service.get_safety_incident(incident_id)
        if result is None:
            raise HTTPException(404, "Unknown safety incident")
        return result

    @app.post("/safety/incidents/{incident_id}/resolve", dependencies=[Depends(authenticate)])
    def resolve_incident(incident_id: str, request: ResolveIncidentArgs, service=safety_dependency):
        result = service.resolve_safety_incident(incident_id, request.status, request.note)
        if result is None:
            raise HTTPException(404, "Unknown safety incident")
        return result

    @app.get("/v1/providers", dependencies=[Depends(authenticate)])
    def providers():
        return public_providers(runtime)

    @app.get("/v1/providers/{provider_key}/models", dependencies=[Depends(authenticate)])
    def models(provider_key: str):
        if provider_key not in runtime.providers:
            raise HTTPException(404, "Unknown provider")
        return runtime.provider_models(provider_key)

    @app.get("/v1/sessions", dependencies=[Depends(authenticate)])
    def sessions(limit: int = Query(default=200, ge=1, le=200)):
        return [asdict(session) for session in runtime.list_sessions(limit)]

    @app.get("/v1/sessions/{session_id}/turns", dependencies=[Depends(authenticate)])
    def turns(session_id: str):
        if len(session_id) != 32 or any(c not in "0123456789abcdef" for c in session_id):
            raise HTTPException(404, "Unknown session")
        return [{"user": t.get("user", ""), "assistant_final": t.get("assistant_final", "")}
                for t in runtime.load_original_turns(session_id)]

    @app.post("/v1/commands", dependencies=[Depends(authenticate)])
    def command(request: CommandRequest):
        status, body = ledger.execute(request)
        return JSONResponse(body, status_code=status)

    @app.websocket("/v1/events")
    async def events(websocket: WebSocket):
        if not authorized(websocket.headers):
            await websocket.close(code=1008)
            return
        selected = None
        client_id = None
        try:
            await websocket.accept()
            session_id = websocket.query_params.get("session_id") or None
            resume_recent = websocket.query_params.get("resume_recent") == "1"
            selection = int(websocket.query_params.get("selection", "0"))
            if resume_recent and session_id is None and isinstance(runtime, ConversationManager):
                selected = await asyncio.to_thread(runtime.recent_chat)
            else:
                selected = await asyncio.to_thread(selected_runtime, session_id)
            session_id = selected.state.chat_session_id if multi_chat else None
            client_id = selected.attach_client(can_approve=False)
            try:
                cursor = int(websocket.query_params["after"])
            except (KeyError, ValueError):
                cursor = None
            if websocket.query_params.get("server_id") != server_id:
                cursor = None
            previous = None
            while True:
                frame = await asyncio.to_thread(conversation_frame, session_id, cursor, selection)
                snapshot = frame["snapshot"]
                marker = (
                    snapshot["sequence"], snapshot["context_telemetry"], snapshot["context_rebase_recent"],
                    frame["state"], frame["pending"], frame.get("activity"),
                )
                if marker != previous:
                    await websocket.send_json(frame)
                    previous = marker
                    cursor = frame["snapshot"]["sequence"]
                try:
                    raw = await asyncio.wait_for(websocket.receive_text(), timeout=0.15)
                    if not multi_chat:
                        continue
                    request: Any = None
                    try:
                        request = json.loads(raw)
                        next_selection = request["selection"]
                        if type(next_selection) is not int or next_selection <= selection:
                            raise ValueError("Invalid selection")
                        if request.get("session_id") is None:
                            raise ValueError("Chat ID is required")
                        target = await asyncio.to_thread(selected_runtime, request["session_id"])
                    except (KeyError, TypeError, ValueError):
                        await websocket.send_json({"selection_error": "Unknown chat selection",
                                                   "selection": request.get("selection") if isinstance(request, dict) else None,
                                                   "session_id": session_id})
                        continue
                    selected.detach_client(client_id)
                    selected = target
                    client_id = selected.attach_client(can_approve=False)
                    opened_id = selected.state.chat_session_id
                    if (resume_recent and isinstance(runtime, ConversationManager)
                            and opened_id is not None and opened_id != session_id):
                        await asyncio.to_thread(runtime.remember_chat, opened_id)
                    session_id = opened_id
                    selection = next_selection
                    cursor, previous = None, None
                except TimeoutError:
                    pass
        except (WebSocketDisconnect, RuntimeError, ValueError):
            pass
        finally:
            if selected is not None and client_id is not None:
                selected.detach_client(client_id)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--allowed-host", action="append", default=[])
    parser.add_argument("--max-parallel-runs", type=int, default=4)
    parser.add_argument('--desktop-approval', action='store_true', help='Review requests on the local Windows desktop')
    args = parser.parse_args()
    token = os.environ.get("AI_AGENT_TOKEN", "")
    if len(token) < 32:
        parser.error("Set AI_AGENT_TOKEN to a strong random token (at least 32 characters)")
    import uvicorn

    from runtime.bootstrap import create_conversation_manager
    from runtime.desktop_approval import DesktopApproval
    desktop = DesktopApproval() if args.desktop_approval and os.name == 'nt' else None
    app = create_server(
        create_conversation_manager(durable=True, max_parallel_runs=args.max_parallel_runs, desktop_review=desktop),
        token=token,
        allowed_hosts=["localhost", "127.0.0.1", "[::1]", *args.allowed_host],
    )
    uvicorn.run(app, host="127.0.0.1", port=args.port, proxy_headers=False, access_log=False)


if __name__ == "__main__":
    main()
