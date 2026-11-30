"""Exercise processes and replayable events, independent of their transport."""

import asyncio
import codecs
import json
import os
import secrets
import signal
import sys
import time
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from .exercises import Exercise


class RunSession:
    def __init__(self, school_id: str, owner: str, exercise: Exercise, max_output_bytes: int):
        self.id = secrets.token_urlsafe(24)
        self.school_id = school_id
        self.owner = owner
        self.exercise = exercise
        self.max_output_bytes = max_output_bytes
        self.created_at = self.last_seen = time.monotonic()
        self.completed_at: float | None = None
        self.events: list[dict] = []
        self.condition = asyncio.Condition()
        self.input_lock = asyncio.Lock()
        self.stop_lock = asyncio.Lock()
        self.input_ids: set[str] = set()
        self.process: asyncio.subprocess.Process | None = None
        self.stop_reason: str | None = None
        self.output_bytes = 0
        self.task: asyncio.Task | None = None

    def touch(self) -> None:
        self.last_seen = time.monotonic()

    def events_after(self, cursor: int) -> list[dict]:
        return self.events[cursor:]

    async def wait_for_events(self, cursor: int, timeout: float = 10) -> list[dict]:
        async with self.condition:
            if len(self.events) <= cursor:
                with suppress(TimeoutError):
                    await asyncio.wait_for(
                        self.condition.wait_for(lambda: len(self.events) > cursor), timeout
                    )
            return self.events_after(cursor)

    async def _publish(self, event: dict) -> None:
        async with self.condition:
            self.events.append({"seq": len(self.events) + 1, **event})
            self.condition.notify_all()

    async def execute(self) -> None:
        try:
            with TemporaryDirectory(prefix="fakebook-run-") as temporary_dir:
                result_path = Path(temporary_dir) / "result.json"
                self.process = await asyncio.create_subprocess_exec(
                    sys.executable, "-u", "-m", "backend.exercise_runner",
                    str(self.exercise.entrypoint), str(result_path),
                    self.exercise.result_variable,
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                    cwd=temporary_dir,
                    start_new_session=True,
                    env={**os.environ, "PYTHONUNBUFFERED": "1"},
                )
                await self._publish({"type": "status", "status": "running"})
                output_task = asyncio.create_task(self._stream_output())
                if self.stop_reason:
                    await self._terminate()
                await self.process.wait()
                try:
                    await asyncio.wait_for(output_task, timeout=2)
                except TimeoutError:
                    # A child of the exercise may still hold the stdout pipe open.
                    with suppress(ProcessLookupError):
                        os.killpg(self.process.pid, signal.SIGKILL)
                result = self._read_result(result_path)
                if self.stop_reason:
                    result["success"] = False
                    result["reason"] = self.stop_reason
                await self._publish({
                    "type": "completed", **result,
                    "successPath": self.exercise.success_path if result.get("success") else None,
                })
        except Exception:
            if self.process is not None and self.process.returncode is None:
                await self._terminate()
            await self._publish({
                "type": "completed", "success": False, "error": "exercise_failed",
                "successPath": None,
            })
        finally:
            self.completed_at = time.monotonic()

    async def _stream_output(self) -> None:
        assert self.process is not None and self.process.stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while chunk := await self.process.stdout.read(1024):
            self.output_bytes += len(chunk)
            if self.output_bytes > self.max_output_bytes:
                self.stop_reason = "output_limit"
                await self._terminate()
                break
            text = decoder.decode(chunk)
            if text:
                await self._publish({"type": "output", "text": text})
        remaining = decoder.decode(b"", final=True)
        if remaining:
            await self._publish({"type": "output", "text": remaining})

    async def send_input(self, action_id: str, value: str) -> bool:
        async with self.input_lock:
            if action_id in self.input_ids:
                return True
            if (self.completed_at is not None or self.stop_reason or self.process is None
                    or self.process.returncode is not None or self.process.stdin is None):
                return False
            try:
                self.process.stdin.write((value + "\n").encode())
                await self.process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                return False
            self.input_ids.add(action_id)
            return True

    async def stop(self, reason: str = "stopped") -> None:
        async with self.stop_lock:
            if self.completed_at is not None:
                return
            self.stop_reason = self.stop_reason or reason
            await self._terminate()

    async def _terminate(self) -> None:
        process = self.process
        if process is None or process.returncode is not None:
            return
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=2)
        except TimeoutError:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await process.wait()

    @staticmethod
    def _read_result(result_path: Path) -> dict:
        if not result_path.is_file():
            return {"success": False, "error": "exercise_failed"}
        try:
            result = json.loads(result_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {"success": False, "error": "invalid_result"}
        return result if isinstance(result, dict) else {"success": False}


class RunManager:
    def __init__(self, max_output_bytes: int, disconnect_seconds: int = 600,
                 max_run_seconds: int = 3600, retention_seconds: int = 600):
        self.max_output_bytes = max_output_bytes
        self.disconnect_seconds = disconnect_seconds
        self.max_run_seconds = max_run_seconds
        self.retention_seconds = retention_seconds
        self.sessions: dict[str, RunSession] = {}
        self.starts: dict[tuple[str, str, str], str] = {}
        self.lock = asyncio.Lock()

    async def start(self, school_id: str, owner: str, exercise: Exercise,
                    request_id: str) -> RunSession:
        key = (school_id, owner, request_id)
        async with self.lock:
            if run_id := self.starts.get(key):
                session = self.sessions[run_id]
                if session.exercise.exercise_id != exercise.exercise_id:
                    raise ValueError("Request ID belongs to another exercise")
                return session
            active = [s for s in self.sessions.values() if s.completed_at is None]
            if any(s.owner == owner and s.school_id == school_id for s in active):
                raise ValueError("An exercise is already running in this browser")
            if len(active) >= 100 or sum(s.school_id == school_id for s in active) >= 35:
                raise ValueError("Too many exercises are running")
            session = RunSession(school_id, owner, exercise, self.max_output_bytes)
            self.sessions[session.id] = session
            self.starts[key] = session.id
            session.task = asyncio.create_task(session.execute())
            return session

    def get(self, run_id: str, school_id: str, owner: str) -> RunSession | None:
        session = self.sessions.get(run_id)
        if session and session.school_id == school_id and session.owner == owner:
            session.touch()
            return session
        return None

    async def sweep(self) -> None:
        now = time.monotonic()
        for session in list(self.sessions.values()):
            if session.completed_at is None:
                if now - session.created_at > self.max_run_seconds:
                    await session.stop("timeout")
                elif now - session.last_seen > self.disconnect_seconds:
                    await session.stop("disconnected")
            elif now - session.completed_at > self.retention_seconds:
                self.sessions.pop(session.id, None)
        self.starts = {key: run_id for key, run_id in self.starts.items()
                       if run_id in self.sessions}

    async def shutdown(self) -> None:
        for session in list(self.sessions.values()):
            await session.stop("stopped")
        loop = asyncio.get_running_loop()
        await asyncio.gather(*(s.task for s in self.sessions.values()
                               if s.task and s.task.get_loop() is loop),
                             return_exceptions=True)
