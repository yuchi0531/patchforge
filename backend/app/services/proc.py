"""Small process-execution helper shared by the service layer.

SPEC §2.5 requires:

* ``asyncio.create_subprocess_exec`` with ``start_new_session=True`` so that a
  whole Java process tree can be cancelled,
* a hard timeout,
* ``os.killpg`` for cancellation (used by ``POST /api/builds/{id}/cancel``),
* streaming of stdout/stderr into ``data/builds/<id>/log.txt``.

The implementation is intentionally dependency free (no anyio/trio magic) so it
can be unit tested with plain ``asyncio.run``.
"""

from __future__ import annotations

import asyncio
import os
import re
import signal
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Sequence

LineCallback = Callable[[str, str], None]  # (stream, line)
PidCallback = Callable[[int], None]

TERM_GRACE_SECONDS = 5.0


class ProcessError(RuntimeError):
    """Raised when the executable itself cannot be started."""


_SENSITIVE_FLAG = re.compile(r"(?:pass(?:word)?|secret|token)$", re.I)


def redact_argv(argv: Sequence[str]) -> list[str]:
    """Mask secret values (keystore passwords) before logging/DB storage."""
    redacted: list[str] = []
    mask_next = False
    for token in argv:
        text = str(token)
        if mask_next:
            redacted.append("[REDACTED]")
            mask_next = False
            continue
        flag_name = text.split("=", 1)[0]
        if text.startswith("--") and _SENSITIVE_FLAG.search(flag_name):
            if "=" in text:
                flag, _value = text.split("=", 1)
                redacted.append(f"{flag}=[REDACTED]")
            else:
                redacted.append(text)
                mask_next = True
            continue
        redacted.append(text)
    return redacted


@dataclass
class ProcessResult:
    cmd: list[str]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    cancelled: bool = False
    duration_seconds: float = 0.0
    log_path: Path | None = None

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.cancelled

    def tail(self, limit: int = 4000) -> str:
        merged = "\n".join(part for part in (self.stdout, self.stderr) if part.strip())
        if len(merged) <= limit:
            return merged
        return "…" + merged[-limit:]

    def to_dict(self) -> dict:
        return {
            "cmd": self.cmd,
            "returncode": self.returncode,
            "timed_out": self.timed_out,
            "cancelled": self.cancelled,
            "duration_seconds": round(self.duration_seconds, 3),
            "log_path": str(self.log_path) if self.log_path else None,
        }


def _decode(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


class ProcessRunner:
    """Run one command, stream its output and allow external cancellation."""

    def __init__(
        self,
        *,
        timeout: float | None = None,
        env: Mapping[str, str] | None = None,
        cwd: str | Path | None = None,
        log_path: str | Path | None = None,
        on_line: LineCallback | None = None,
        on_start: PidCallback | None = None,
    ) -> None:
        self.timeout = timeout
        self.env = dict(env or {})
        self.cwd = str(cwd) if cwd else None
        self.log_path = Path(log_path) if log_path else None
        self.on_line = on_line
        self.on_start = on_start
        self._proc: asyncio.subprocess.Process | None = None
        self._cancel_requested = False
        self._cancel_signal = signal.SIGTERM

    # -- introspection ---------------------------------------------------
    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None and self._proc.returncode is None else None

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_requested

    # -- control ---------------------------------------------------------
    def cancel(self, sig: int = signal.SIGTERM) -> bool:
        """Send ``sig`` to the process group.  Safe to call from another task."""
        self._cancel_requested = True
        self._cancel_signal = sig
        return self._signall(sig)

    def _signall(self, sig: int) -> bool:
        pid = self.pid
        if pid is None:
            return False
        try:
            pgid = os.getpgid(pid)
        except ProcessLookupError:
            return False
        try:
            os.killpg(pgid, sig)
            return True
        except (ProcessLookupError, PermissionError):
            try:
                assert self._proc is not None
                self._proc.kill()
                return True
            except ProcessLookupError:
                return False

    async def _terminate(self) -> None:
        if self._proc is None or self._proc.returncode is not None:
            return
        self._signall(signal.SIGTERM)
        try:
            await asyncio.wait_for(self._proc.wait(), TERM_GRACE_SECONDS)
        except asyncio.TimeoutError:
            self._signall(signal.SIGKILL)
            await self._proc.wait()

    # -- execution -------------------------------------------------------
    async def run(self, cmd: Sequence[str]) -> ProcessResult:
        argv = [str(part) for part in cmd]
        started = time.monotonic()
        env = os.environ.copy()
        env.update({key: str(value) for key, value in self.env.items() if value is not None})
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)

        try:
            self._proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.cwd,
                env=env,
                start_new_session=True,
            )
        except (FileNotFoundError, PermissionError, NotImplementedError) as exc:
            raise ProcessError(f"failed to start {argv[0]}: {exc}") from exc

        if self.on_start is not None and self._proc.pid:
            try:
                self.on_start(self._proc.pid)
            except Exception:  # pragma: no cover - callback must not abort the run
                pass

        stdout_chunks: list[str] = []
        stderr_chunks: list[str] = []
        log_handle = None
        if self.log_path is not None:
            log_handle = open(self.log_path, "ab", buffering=0)
            try:
                log_handle.write(
                    f"$ {' '.join(redact_argv(argv))}\n".encode("utf-8")
                )
            except OSError:
                log_handle = None

        pump_stdout = asyncio.create_task(
            self._pump(self._proc.stdout, "stdout", stdout_chunks, log_handle)
        )
        pump_stderr = asyncio.create_task(
            self._pump(self._proc.stderr, "stderr", stderr_chunks, log_handle)
        )

        timed_out = False
        try:
            if self.timeout and self.timeout > 0:
                returncode = await asyncio.wait_for(self._proc.wait(), self.timeout)
            else:
                returncode = await self._proc.wait()
        except asyncio.TimeoutError:
            timed_out = True
            await self._terminate()
            returncode = self._proc.returncode if self._proc.returncode is not None else -1
        finally:
            await asyncio.gather(pump_stdout, pump_stderr, return_exceptions=True)
            if log_handle is not None:
                try:
                    log_handle.write(b"\n")
                    log_handle.close()
                except OSError:
                    pass
            proc = self._proc
            self._proc = None

        # ``cancel()`` may have arrived before the process was spawned; in that
        # case stop it as soon as we notice.
        if self._cancel_requested and returncode == 0 and proc is not None:
            self._signall(signal.SIGTERM)

        return ProcessResult(
            cmd=redact_argv(argv),
            returncode=returncode,
            stdout="\n".join(stdout_chunks),
            stderr="\n".join(stderr_chunks),
            timed_out=timed_out,
            cancelled=self._cancel_requested,
            duration_seconds=time.monotonic() - started,
            log_path=self.log_path,
        )

    async def _pump(
        self,
        stream: asyncio.StreamReader | None,
        name: str,
        chunks: list[str],
        log_handle,
    ) -> None:
        if stream is None:
            return
        while True:
            line = await stream.readline()
            if not line:
                break
            text = _decode(line).rstrip("\r\n")
            chunks.append(text)
            if log_handle is not None:
                try:
                    log_handle.write((text + "\n").encode("utf-8", "replace"))
                except OSError:
                    pass
            if self.on_line is not None:
                try:
                    self.on_line(name, text)
                except Exception:  # pragma: no cover
                    pass


async def run_process(
    cmd: Sequence[str],
    *,
    timeout: float | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
    log_path: str | Path | None = None,
    on_line: LineCallback | None = None,
    on_start: PidCallback | None = None,
) -> ProcessResult:
    runner = ProcessRunner(
        timeout=timeout, env=env, cwd=cwd, log_path=log_path, on_line=on_line, on_start=on_start
    )
    return await runner.run(cmd)


def kill_group(pid: int, sig: int = signal.SIGTERM) -> bool:
    """Terminate the process group led by ``pid`` (SPEC §2.5 cancellation).

    Raises :class:`ProcessError` when the group cannot be signalled so callers
    (``POST /api/builds/{id}/cancel``) fall back to their own ``killpg``.
    """
    try:
        numeric = int(pid)
    except (TypeError, ValueError) as exc:
        raise ProcessError(f"invalid pid: {pid!r}") from exc
    if numeric <= 0:
        raise ProcessError(f"invalid pid: {numeric}")
    try:
        pgid = os.getpgid(numeric)
    except ProcessLookupError as exc:
        raise ProcessError(f"process {numeric} is not running") from exc
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError) as exc:
        raise ProcessError(f"killpg({pgid}, {sig}) failed: {exc}") from exc
    return True
