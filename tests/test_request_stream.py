"""The desktop app holds the engine's standard input open as a pipe, and the
engine always has a read waiting on it."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest

_ENGINE = """
    import multiprocessing, os, sys, threading, time

    def worker(conn):
        conn.send("hello")

    if __name__ == "__main__":
        from vibechek.rpc import _request_stream
        stream = {stream}
        said = []
        threading.Thread(target=lambda: said.append(stream.readline()), daemon=True).start()
        time.sleep(0.5)
        ctx = multiprocessing.get_context("spawn")
        ours, theirs = ctx.Pipe()
        process = ctx.Process(target=worker, args=(theirs,), daemon=True)
        process.start()
        print("started" if ours.poll({wait}) else "stuck", flush=True)
        process.kill()
        while not said:
            time.sleep(0.05)
        print("heard", said[0].strip(), flush=True)
        os._exit(0)
"""


def _run(tmp_path: Path, stream: str, wait: int) -> list[str]:
    script = tmp_path / "engine.py"
    script.write_text(textwrap.dedent(_ENGINE.format(stream=stream, wait=wait)), encoding="utf-8")
    root = str(Path(__file__).parent.parent)
    engine = subprocess.Popen(
        [sys.executable, str(script)], text=True, encoding="utf-8",
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        env={**os.environ, "PYTHONPATH": root},
    )
    # Ends the reads below if the engine never answers.
    limit = threading.Timer(120, engine.kill)
    limit.start()
    try:
        first = engine.stdout.readline().strip()
        engine.stdin.write("ping\n")
        engine.stdin.flush()
        return [first, engine.stdout.readline().strip()]
    finally:
        limit.cancel()
        engine.kill()
        engine.communicate()


def test_a_worker_starts_while_the_engine_waits_for_a_request(tmp_path: Path) -> None:
    """Analysis on the desktop starts its workers in exactly this state."""
    assert _run(tmp_path, "_request_stream()", 60) == ["started", "heard ping"]


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows holds the pipe")
def test_a_worker_does_not_start_behind_plain_standard_input(tmp_path: Path) -> None:
    """Why the engine moves its input away. Once a worker does start here, on every
    Windows in use, the move is no longer needed and this test can go with it."""
    assert _run(tmp_path, "sys.stdin", 8)[0] == "stuck"


def test_numpy_loads_with_one_math_thread():
    """Its math library reserves memory for every thread, in every worker."""
    code = (
        "import os, sys, vibechek.analyzer\n"
        "print(os.environ['OPENBLAS_NUM_THREADS'], 'numpy' in sys.modules)"
    )
    env = {k: v for k, v in os.environ.items() if k != "OPENBLAS_NUM_THREADS"}
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    out = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60
    )
    assert out.stdout.split() == ["1", "False"], out.stderr
