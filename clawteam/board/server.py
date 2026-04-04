"""Lightweight HTTP server for the Web UI dashboard (stdlib only)."""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from clawteam.board.collector import BoardCollector
from clawteam.team.mailbox import MailboxManager
from clawteam.team.manager import TeamManager
from clawteam.team.models import TaskPriority, TaskStatus
from clawteam.team.tasks import TaskStore

_STATIC_DIR = Path(__file__).parent / "static"


@dataclass
class TeamSnapshotCache:
    """Tiny TTL cache for full team snapshots shared across HTTP handlers."""

    ttl_seconds: float
    _entries: dict[str, tuple[float, dict]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def get(self, team_name: str, loader) -> dict:
        with self._lock:
            entry = self._entries.get(team_name)
            if entry and time.monotonic() - entry[0] < self.ttl_seconds:
                return entry[1]

        # Load outside the lock so one slow collector run does not block all
        # other readers. Concurrent expiry can trigger duplicate refreshes, but
        # this path only rebuilds an in-memory snapshot and the latest result wins.
        data = loader()
        loaded_at = time.monotonic()
        with self._lock:
            self._entries[team_name] = (loaded_at, data)
        return data


class BoardHandler(BaseHTTPRequestHandler):
    """HTTP handler for the board Web UI."""

    collector: BoardCollector
    default_team: str = ""
    interval: float = 2.0
    team_cache: TeamSnapshotCache

    def do_GET(self):
        path = self.path.split("?")[0]

        if path == "/" or path == "/index.html":
            self._serve_static("index.html", "text/html")
        elif path == "/api/overview":
            self._serve_json(self.collector.collect_overview())
        elif path.startswith("/api/team/"):
            team_name = path[len("/api/team/"):].strip("/")
            if not team_name:
                self.send_error(400, "Team name required")
                return
            self._serve_team(team_name)
        elif path.startswith("/api/events/"):
            team_name = path[len("/api/events/"):].strip("/")
            if not team_name:
                self.send_error(400, "Team name required")
                return
            self._serve_sse(team_name)
        else:
            self.send_error(404)

    def do_POST(self):
        path = self.path.split("?")[0]
        if not path.startswith("/api/team/"):
            self.send_error(404)
            return

        suffix = path[len("/api/team/"):].strip("/")
        if not suffix:
            self.send_error(400, "Team name required")
            return

        parts = suffix.split("/")
        if len(parts) == 2:
            team_name, action = parts
            if action == "message":
                self._handle_send_message(team_name)
                return
            if action == "broadcast":
                self._handle_broadcast(team_name)
                return
        elif len(parts) == 3:
            team_name, collection, task_id = parts
            if collection == "tasks":
                self._handle_update_task(team_name, task_id)
                return
        self.send_error(404)

    def _serve_static(self, filename: str, content_type: str):
        filepath = _STATIC_DIR / filename
        if not filepath.exists():
            self.send_error(404, f"Static file not found: {filename}")
            return
        content = filepath.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _serve_json(self, data, status: int = 200):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict:
        content_length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(content_length) if content_length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("Invalid JSON body") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def _validate_team(self, team_name: str):
        config = TeamManager.get_team(team_name)
        if not config:
            raise ValueError(f"Team '{team_name}' not found")
        return config

    def _message_sender(self) -> str:
        return "web"

    def _handle_send_message(self, team_name: str):
        try:
            config = self._validate_team(team_name)
            payload = self._read_json_body()
            to = str(payload.get("to") or "").strip()
            content = str(payload.get("content") or "").strip()
            if not to:
                raise ValueError("Recipient is required")
            if not content:
                raise ValueError("Message content is required")
            if len(content) > 4000:
                raise ValueError("Message content is too long")
            resolved_member = TeamManager.get_member(team_name, to)
            if resolved_member is None:
                matches = [member for member in config.members if TeamManager.inbox_name_for(member) == to]
                if len(matches) == 1:
                    resolved_member = matches[0]
            if resolved_member is None:
                raise ValueError(f"Agent '{to}' not found in team '{team_name}'")

            msg = MailboxManager(team_name).send(
                from_agent=self._message_sender(),
                to=to,
                content=content,
            )
            self.team_cache._entries.pop(team_name, None)
            self._serve_json(json.loads(msg.model_dump_json(by_alias=True, exclude_none=True)), status=201)
        except ValueError as exc:
            self._serve_json({"error": str(exc)}, status=400)

    def _handle_broadcast(self, team_name: str):
        try:
            self._validate_team(team_name)
            payload = self._read_json_body()
            content = str(payload.get("content") or "").strip()
            if not content:
                raise ValueError("Message content is required")
            if len(content) > 4000:
                raise ValueError("Message content is too long")

            messages = MailboxManager(team_name).broadcast(
                from_agent=self._message_sender(),
                content=content,
            )
            self.team_cache._entries.pop(team_name, None)
            self._serve_json(
                {
                    "count": len(messages),
                    "recipients": [m.to for m in messages],
                },
                status=201,
            )
        except ValueError as exc:
            self._serve_json({"error": str(exc)}, status=400)

    def _task_store(self, team_name: str) -> TaskStore:
        self._validate_team(team_name)
        return TaskStore(team_name)

    def _coerce_priority(self, value: str | None) -> TaskPriority | None:
        if value in (None, ""):
            return None
        try:
            return TaskPriority(value)
        except ValueError as exc:
            raise ValueError("Invalid priority") from exc

    def _coerce_status(self, value: str | None) -> TaskStatus | None:
        if value in (None, ""):
            return None
        try:
            return TaskStatus(value)
        except ValueError as exc:
            raise ValueError("Invalid status") from exc

    def _handle_update_task(self, team_name: str, task_id: str):
        try:
            payload = self._read_json_body()
            status = self._coerce_status(str(payload.get("status") or "").strip() or None)
            owner = payload.get("owner")
            description = payload.get("description")
            priority = self._coerce_priority(str(payload.get("priority") or "").strip() or None)

            owner_value = None
            if owner is not None:
                owner_value = str(owner).strip()
                if owner_value and TeamManager.get_member(team_name, owner_value) is None:
                    raise ValueError(f"Agent '{owner_value}' not found in team '{team_name}'")
            description_value = None
            if description is not None:
                description_value = str(description).strip()
                if len(description_value) > 4000:
                    raise ValueError("Task description is too long")

            if status is None and owner is None and description is None and priority is None:
                raise ValueError("No supported task fields provided")

            caller = self._message_sender() if status == TaskStatus.in_progress else ""
            task = self._task_store(team_name).update(
                task_id=task_id,
                status=status,
                owner=owner_value,
                description=description_value,
                priority=priority,
                caller=caller,
                force=False,
            )
            if task is None:
                self._serve_json({"error": f"Task '{task_id}' not found"}, status=404)
                return
            self.team_cache._entries.pop(team_name, None)
            self._serve_json(json.loads(task.model_dump_json(by_alias=True, exclude_none=True)))
        except ValueError as exc:
            self._serve_json({"error": str(exc)}, status=400)

    def _serve_team(self, team_name: str):
        try:
            data = self.collector.collect_team(team_name)
            self._serve_json(data)
        except ValueError as e:
            body = json.dumps({"error": str(e)}).encode("utf-8")
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    def _serve_sse(self, team_name: str):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            while True:
                try:
                    data = self.team_cache.get(
                        team_name,
                        lambda: self.collector.collect_team(team_name),
                    )
                except ValueError as e:
                    data = {"error": str(e)}
                payload = json.dumps(data, ensure_ascii=False)
                self.wfile.write(f"data: {payload}\n\n".encode("utf-8"))
                self.wfile.flush()
                time.sleep(self.interval)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def log_message(self, format, *args):
        # Suppress default stderr logging for SSE connections
        first = str(args[0]) if args else ""
        if "/api/events/" not in first:
            super().log_message(format, *args)


def serve(
    host: str = "127.0.0.1",
    port: int = 8080,
    default_team: str = "",
    interval: float = 2.0,
):
    """Start the Web UI server."""
    collector = BoardCollector()
    BoardHandler.collector = collector
    BoardHandler.default_team = default_team
    BoardHandler.interval = interval
    BoardHandler.team_cache = TeamSnapshotCache(ttl_seconds=interval)

    server = ThreadingHTTPServer((host, port), BoardHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
