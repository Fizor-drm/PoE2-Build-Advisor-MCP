import asyncio
import json
import os
import shutil
import sys
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Callable

from .build import Build
from .codec import MAX_XML, InputError
from .runtime import runtime_dir


class BackgroundLockCancelled(Exception):
    """Raised when a background lock waiter is cancelled before acquiring the lock."""


class _PriorityLock:
    """Async lock that prioritizes normal tool callers over background optimizer evaluations."""

    def __init__(self) -> None:
        self._cond = asyncio.Condition()
        self._held = False
        self._high_waiters = 0

    def locked(self) -> bool:
        return self._held

    @property
    def has_normal_waiters(self) -> bool:
        return self._high_waiters > 0

    async def acquire(self) -> None:
        async with self._cond:
            self._high_waiters += 1
            acquired = False
            try:
                while self._held:
                    await self._cond.wait()
                self._held = True
                acquired = True
            finally:
                self._high_waiters -= 1
                if not acquired and not self._held and self._high_waiters == 0:
                    self._cond.notify_all()

    async def acquire_background(
        self,
        on_pause: Callable[[], None] | None = None,
        on_resume: Callable[[], None] | None = None,
        cancel_event: asyncio.Event | None = None,
        deadline: float | None = None,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise BackgroundLockCancelled()
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError()

        watcher: asyncio.Task[None] | None = None
        if cancel_event is not None:

            async def _watch_cancel() -> None:
                await cancel_event.wait()
                async with self._cond:
                    self._cond.notify_all()

            watcher = asyncio.create_task(_watch_cancel())

        try:
            async with self._cond:
                paused = False
                while self._held or self._high_waiters > 0:
                    if cancel_event is not None and cancel_event.is_set():
                        raise BackgroundLockCancelled()
                    if not paused and on_pause is not None:
                        paused = True
                        on_pause()
                    if deadline is not None:
                        rem = deadline - time.monotonic()
                        if rem <= 0.0:
                            raise TimeoutError()
                        await asyncio.wait_for(self._cond.wait(), timeout=rem)
                    else:
                        await self._cond.wait()
                if cancel_event is not None and cancel_event.is_set():
                    raise BackgroundLockCancelled()
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError()
                self._held = True
                if paused and on_resume is not None:
                    on_resume()
        finally:
            if watcher is not None and not watcher.done():
                watcher.cancel()
                with suppress(asyncio.CancelledError):
                    await watcher

    async def release(self) -> None:
        async with self._cond:
            self._held = False
            self._cond.notify_all()

    async def __aenter__(self) -> None:
        await self.acquire()

    async def __aexit__(self, exc_type, exc, tb) -> None:
        await self.release()


class Bridge:
    def __init__(self):
        self.lock = _PriorityLock()
        self.process: asyncio.subprocess.Process | None = None
        self.loaded: Build | None = None

    @asynccontextmanager
    async def background_lock(
        self,
        on_pause: Callable[[], None] | None = None,
        on_resume: Callable[[], None] | None = None,
        cancel_event: asyncio.Event | None = None,
        deadline: float | None = None,
    ):
        await self.lock.acquire_background(
            on_pause=on_pause,
            on_resume=on_resume,
            cancel_event=cancel_event,
            deadline=deadline,
        )
        try:
            yield
        finally:
            await self.lock.release()

    async def close(self):
        self.loaded = None
        process, self.process = self.process, None
        if process is not None:
            if process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
            await process.wait()

    async def _start(self):
        runtime = runtime_dir()
        runner = os.getenv("POE2_ADVISOR_LUAJIT") or shutil.which("luajit")
        if (
            sys.platform == "win32"
            and (runtime / "lua51.dll").is_file()
            and not os.getenv("POE2_ADVISOR_LUAJIT")
        ):
            cmd = [sys.executable, "-m", "poe2_advisor.lua_host"]
        elif runner:
            cmd = [runner, str(Path(__file__).with_name("worker.lua"))]
        else:
            cmd = []
        if not cmd or not (runtime / "HeadlessWrapper.lua").is_file():
            raise InputError(
                "pob_runtime_missing", "PoB2 runtime is not installed.", "Run: poe2-advisor setup pob2"
            )
        try:
            self.process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=runtime,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                limit=14 * MAX_XML,
            )
        except OSError as exc:
            raise InputError(
                "pob_runtime_missing", "Cannot start LuaJIT.", "Run: poe2-advisor setup pob2"
            ) from exc
        if not (await self._read()).get("ready"):
            raise ConnectionError("PoB2 startup failed")

    async def _read(self) -> dict:
        assert self.process and self.process.stdout
        line = await self.process.stdout.readline()
        if not line:
            raise ConnectionError("PoB2 worker exited")
        return json.loads(line)

    async def _send(self, **request) -> dict:
        assert self.process and self.process.stdin
        self.process.stdin.write(json.dumps(request, ensure_ascii=False).encode() + b"\n")
        await self.process.stdin.drain()
        result = await self._read()
        if code := result.get("error"):
            raise InputError(
                code,
                result.get("detail", "Replacement requires another equipment slot."),
                "Check the item text, equipment slot and weapon set.",
            )
        return result

    async def index(self, timeout: float) -> dict:
        """Fetch live canonical tree/class/gem/quest data from the resident PoB2 worker."""
        for attempt in range(2):
            try:
                async with asyncio.timeout(timeout):
                    if self.process is None:
                        await self._start()
                    return await self._send(op="index")
            except InputError as exc:
                if exc.code == "pob_calc_failed":
                    await self.close()
                raise
            except asyncio.CancelledError:
                await self.close()
                raise
            except (TimeoutError, OSError, ValueError) as exc:
                await self.close()
                if attempt:
                    code = "pob_calc_timeout" if isinstance(exc, TimeoutError) else "pob_calc_failed"
                    raise InputError(
                        code, "PoB2 failed to export game index after a restart.", "Check the runtime."
                    ) from exc
        raise AssertionError("unreachable")

    async def recalc(
        self,
        xml: str,
        timeout: float,
        *,
        max_attempts: int = 2,
        deadline: float | None = None,
    ) -> dict:
        """Load candidate XML, recalculate and return saved XML + live calc output.

        Caller holds bridge.lock through Python slot commit and sets bridge.loaded only after commit.
        Honors a single monotonic absolute `deadline` across retries so a timed-out attempt never
        triggers a second worker call past the deadline.
        """
        attempts_limit = max(1, int(max_attempts))
        for attempt in range(attempts_limit):
            deadline_bound = False
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    err = InputError(
                        "pob_calc_timeout",
                        "PoB2 calculation reached the job deadline.",
                        "Increase max_seconds or reduce search budget.",
                    )
                    setattr(err, "_attempts", attempt)
                    setattr(err, "_deadline_exhausted", True)
                    raise err
                if remaining <= timeout:
                    attempt_timeout = remaining
                    deadline_bound = True
                else:
                    attempt_timeout = timeout
            else:
                attempt_timeout = timeout

            try:
                async with asyncio.timeout(attempt_timeout):
                    if self.process is None:
                        await self._start()
                    self.loaded = None
                    result = await self._send(op="recalc", xml=xml)
                    if deadline is not None and time.monotonic() > deadline:
                        raise TimeoutError("PoB2 calculation exceeded absolute deadline")
                    result["_attempts"] = attempt + 1
                    return result
            except InputError as exc:
                self.loaded = None
                setattr(exc, "_attempts", attempt + 1)
                if exc.code == "pob_calc_failed":
                    await self.close()
                raise
            except asyncio.CancelledError:
                await self.close()
                raise
            except (TimeoutError, OSError, ValueError) as exc:
                await self.close()
                deadline_exhausted = deadline is not None and (
                    time.monotonic() >= deadline or (isinstance(exc, TimeoutError) and deadline_bound)
                )
                if attempt + 1 >= attempts_limit or deadline_exhausted:
                    code = (
                        "pob_calc_timeout"
                        if (isinstance(exc, TimeoutError) or deadline_exhausted)
                        else "pob_calc_failed"
                    )
                    err = InputError(
                        code,
                        "PoB2 reached deadline or failed after a restart.",
                        "Check the runtime and build.",
                    )
                    setattr(err, "_attempts", attempt + 1)
                    if deadline_exhausted:
                        setattr(err, "_deadline_exhausted", True)
                    raise err from exc
        raise AssertionError("unreachable")

    async def change(self, build: Build, timeout: float, **request) -> dict:
        """Caller holds lock through Python slot commit. Retry from that committed XML only."""
        for attempt in range(2):
            try:
                async with asyncio.timeout(timeout):
                    if self.process is None:
                        await self._start()
                    if self.loaded is not build:
                        await self._send(op="load", xml=build.xml)
                    self.loaded = None  # Dirty until both the worker and the caller have committed.
                    return await self._send(**request)
            except InputError as exc:
                self.loaded = None
                if exc.code == "pob_calc_failed":
                    await self.close()
                raise
            except asyncio.CancelledError:
                await self.close()
                raise
            except (TimeoutError, OSError, ValueError) as exc:
                await self.close()
                if attempt:
                    code = "pob_calc_timeout" if isinstance(exc, TimeoutError) else "pob_calc_failed"
                    raise InputError(
                        code, "PoB2 failed after a restart.", "Check the runtime and build."
                    ) from exc
        raise AssertionError("unreachable")
