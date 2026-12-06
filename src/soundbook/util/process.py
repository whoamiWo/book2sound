"""Thin subprocess helpers for ffmpeg/ffprobe.

Every call site passes an explicit argv list; nothing is ever run through a
shell, so Chinese book titles and paths with spaces or colons are safe.
"""

from __future__ import annotations

import math
import os
import signal
import subprocess
from dataclasses import dataclass


@dataclass(frozen=True)
class CommandResult:
    argv: list[str]
    returncode: int
    stdout: bytes
    stderr: bytes

    @property
    def stdout_text(self) -> str:
        return self.stdout.decode("utf-8", "replace")

    @property
    def stderr_text(self) -> str:
        return self.stderr.decode("utf-8", "replace")


class CommandError(RuntimeError):
    def __init__(self, result: CommandResult) -> None:
        self.result = result
        tail = result.stderr_text.strip().splitlines()[-5:]
        super().__init__(
            f"command failed (exit {result.returncode}): {' '.join(result.argv[:6])} …\n"
            + "\n".join(tail)
        )


def run(argv: list[str], *, stdin: bytes | None = None, check: bool = True) -> CommandResult:
    try:
        timeout = float(os.environ.get("SOUNDBOOK_FFMPEG_TIMEOUT", "3600"))
    except ValueError as exc:
        raise ValueError("SOUNDBOOK_FFMPEG_TIMEOUT must be a finite positive number") from exc
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("SOUNDBOOK_FFMPEG_TIMEOUT must be a finite positive number")
    proc = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.PIPE if stdin is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = proc.communicate(input=stdin, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise RuntimeError(
                f"command timed out after {timeout:g}s: {' '.join(argv[:6])}") from exc
    except BaseException:
        if proc is not None:
            if proc.poll() is None:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            proc.wait()
        raise
    result = CommandResult(argv=list(argv), returncode=proc.returncode,
                           stdout=stdout, stderr=stderr)
    if check and proc.returncode != 0:
        raise CommandError(result)
    return result
