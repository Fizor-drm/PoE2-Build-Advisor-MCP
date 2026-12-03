import asyncio
import json
import os
import shutil
import sys
from contextlib import suppress
from pathlib import Path

from .build import Build
from .codec import MAX_XML, InputError
from .runtime import runtime_dir


class Bridge:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.process: asyncio.subprocess.Process | None = None
        self.loaded: Build | None = None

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

    async def recalc(self, xml: str, timeout: float) -> dict:
        """Load candidate XML, recalculate and return saved XML + live calc output.

        Caller holds bridge.lock through Python slot commit and sets bridge.loaded only after commit.
        """
        for attempt in range(2):
            try:
                async with asyncio.timeout(timeout):
                    if self.process is None:
                        await self._start()
                    self.loaded = None
                    return await self._send(op="recalc", xml=xml)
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
