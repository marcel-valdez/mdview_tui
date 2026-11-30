"""Non-blocking `MDVIEW_ASK_CMD` v1 subprocess protocol client for mdview.

Spawns an external Q&A backend subprocess in its own process group, sends a
single versioned JSON request on `stdin`, and incrementally drains NDJSON
events (`status`, `delta`, `done`, `error`) from non-blocking `stdout` inside
the viewer's `select` event loop while safely capturing `stderr`.

Usage Example:
  client = AskSubprocessClient.spawn(
      command="mdview-jetski-ask",
      payload=build_ask_request_payload(...),
  )
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import json
import os
import shlex
import signal
import subprocess
import time

import mdview_constants

_MAX_STDERR_CAPTURE_BYTES: int = 8192


class AskBackendError(RuntimeError):
  """Raised when the configured `MDVIEW_ASK_CMD` cannot be parsed or spawned."""


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
def parse_backend_command(cmd_str: str | None) -> tuple[str, ...]:
  """Tokenizes a backend command string using POSIX shell rules.

  Args:
    cmd_str: Command string from `MDVIEW_ASK_CMD` or `[ask].command`.

  Returns:
    Non-empty tuple of argv tokens.

  Raises:
    AskBackendError: When unconfigured or shell tokenization fails.

  Usage Example:
    argv = parse_backend_command("mdview-jetski-ask --fast")
  """
  if not cmd_str or not cmd_str.strip():
    raise AskBackendError(
        "No Q&A backend configured: set MDVIEW_ASK_CMD or [ask].command in "
        "~/.config/mdview/config.toml."
    )
  try:
    tokens = shlex.split(cmd_str)
  except ValueError as exc:
    raise AskBackendError(
        f"Invalid Q&A backend command ({exc}): check MDVIEW_ASK_CMD or "
        "[ask].command."
    ) from exc
  if not tokens:
    raise AskBackendError(
        "No Q&A backend configured: set MDVIEW_ASK_CMD or [ask].command."
    )
  expanded = tuple(
      os.path.expanduser(tok) if (tok == "~" or tok.startswith("~/")) else tok
      for tok in tokens
  )
  return expanded


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
def build_ask_request_payload(
    *,
    thread_id: str,
    filepath: str,
    line: int,
    excerpt: str,
    question: str,
    mode: str,
    session_dir: str | None,
    history: Sequence[Mapping[str, str]],
) -> dict[str, object]:
  """Constructs a `MDVIEW_ASK_CMD` protocol v1 JSON request object.

  Args:
    thread_id: Stable Q&A thread identifier.
    filepath: Canonical path to the open Markdown document.
    line: 1-based raw source anchor line.
    excerpt: Bounded raw Markdown excerpt including nearest preceding heading.
    question: Trimmed question text (without leading `!`).
    mode: `"fast"` or `"deep"`.
    session_dir: Optional external agent session directory path, or `None`.
    history: Thread-scoped completed `{question, answer}` turns.

  Returns:
    JSON-serializable request dictionary.

  Usage Example:
    req = build_ask_request_payload(
        thread_id="thr_1", filepath="/a.md", line=10, excerpt="...",
        question="Why?", mode="fast", session_dir=None, history=(),
    )
  """
  return {
      "protocol_version": mdview_constants.ASK_PROTOCOL_VERSION,
      "thread_id": thread_id,
      "file": os.path.realpath(filepath),
      "line": max(1, int(line)),
      "excerpt": excerpt,
      "question": question,
      "mode": mode,
      "session_dir": session_dir,
      "history": [
          {"question": str(item["question"]), "answer": str(item["answer"])}
          for item in history
      ],
  }


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
class AskSubprocessClient:
  """Manages one asynchronous `MDVIEW_ASK_CMD` child process and its pipes."""

  def __init__(self, proc: subprocess.Popen[bytes]) -> None:
    """Wraps a started `Popen` process with non-blocking stdout/stderr."""
    assert proc.stdout is not None and proc.stderr is not None
    self._proc = proc
    self._stdout_fd: int | None = proc.stdout.fileno()
    self._stderr_fd: int | None = proc.stderr.fileno()
    os.set_blocking(self._stdout_fd, False)
    os.set_blocking(self._stderr_fd, False)
    self._stdout_buf = bytearray()
    self._stderr_buf = bytearray()
    self._saw_delta = False
    self._saw_terminal = False
    self._closed = False

  @classmethod
  def spawn(
      cls,
      command: str,
      payload: Mapping[str, object],
  ) -> AskSubprocessClient:
    """Spawns the backend in its own process group and writes `payload` to stdin.

    Args:
      command: Shell-tokenized backend command string.
      payload: Protocol v1 JSON request dictionary.

    Returns:
      Running `AskSubprocessClient`.

    Raises:
      AskBackendError: If command parsing, spawning, or stdin write fails.

    Usage Example:
      client = AskSubprocessClient.spawn("my-backend", req)
    """
    argv = parse_backend_command(command)
    try:
      proc = subprocess.Popen(
          list(argv),
          stdin=subprocess.PIPE,
          stdout=subprocess.PIPE,
          stderr=subprocess.PIPE,
          start_new_session=True,
      )
    except OSError as exc:
      raise AskBackendError(f"Failed to start Q&A backend '{argv[0]}': {exc}") from exc

    assert proc.stdin is not None
    encoded = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    try:
      proc.stdin.write(encoded)
      proc.stdin.flush()
    except BrokenPipeError:
      pass
    except OSError as exc:
      proc.kill()
      proc.wait()
      raise AskBackendError(f"Failed writing request to backend stdin: {exc}") from exc
    finally:
      try:
        proc.stdin.close()
      except OSError:
        pass
    return cls(proc)

  @property
  def is_closed(self) -> bool:
    """Returns `True` once the child process and pipes have been finalized."""
    return self._closed

  def poll_fds(self) -> list[int]:
    """Returns active non-blocking pipe file descriptors for `select.select`."""
    if self._closed:
      return []
    fds: list[int] = []
    if self._stdout_fd is not None:
      fds.append(self._stdout_fd)
    if self._stderr_fd is not None:
      fds.append(self._stderr_fd)
    return fds

  def _close_stdout(self) -> None:
    if self._stdout_fd is not None:
      self._stdout_fd = None
      if self._proc.stdout is not None:
        try:
          self._proc.stdout.close()
        except OSError:
          pass

  def _close_stderr(self) -> None:
    if self._stderr_fd is not None:
      self._stderr_fd = None
      if self._proc.stderr is not None:
        try:
          self._proc.stderr.close()
        except OSError:
          pass

  def _parse_ndjson_line(self, raw_line: bytes) -> dict[str, object] | None:
    """Parses one NDJSON line, returning `None` for malformed or unknown lines."""
    text = raw_line.decode("utf-8", errors="replace").strip()
    if not text:
      return None
    try:
      obj = json.loads(text)
    except json.JSONDecodeError:
      return None
    if not isinstance(obj, dict):
      return None
    ev_type = obj.get("type")
    if ev_type not in ("status", "delta", "done", "error"):
      return None
    if ev_type == "delta":
      chunk = str(obj.get("text", ""))
      if chunk:
        self._saw_delta = True
    elif ev_type in ("done", "error"):
      self._saw_terminal = True
    return obj

  def stderr_summary(self, max_chars: int = 240) -> str:
    """Returns a bounded single-line summary of captured `stderr` text."""
    text = self._stderr_buf.decode("utf-8", errors="replace").strip()
    if not text:
      return ""
    collapsed = " | ".join(
        line.strip() for line in text.splitlines() if line.strip()
    )
    if len(collapsed) > max_chars:
      return collapsed[: max_chars - 1] + "…"
    return collapsed

  def drain_events(self) -> tuple[list[dict[str, object]], bool]:
    """Reads available pipe data and returns `(events, finished)`.

    Returns:
      Tuple `(parsed_events, is_finished)`. If the backend exited without
      emitting a `done` or `error` event, appends a synthesized terminal
      event (`done` if exit 0 with prior deltas, else `error` with `stderr`
      or exit code summary).

    Usage Example:
      events, finished = client.drain_events()
    """
    if self._closed:
      return [], True

    events: list[dict[str, object]] = []

    if self._stdout_fd is not None:
      while True:
        try:
          chunk = os.read(self._stdout_fd, 4096)
        except BlockingIOError:
          break
        except OSError:
          chunk = b""
        if not chunk:
          self._close_stdout()
          break
        self._stdout_buf.extend(chunk)
        while (nl := self._stdout_buf.find(b"\n")) != -1:
          raw_line = bytes(self._stdout_buf[:nl])
          del self._stdout_buf[: nl + 1]
          parsed = self._parse_ndjson_line(raw_line)
          if parsed is not None:
            events.append(parsed)

    if self._stderr_fd is not None:
      while True:
        try:
          chunk = os.read(self._stderr_fd, 4096)
        except BlockingIOError:
          break
        except OSError:
          chunk = b""
        if not chunk:
          self._close_stderr()
          break
        remaining = _MAX_STDERR_CAPTURE_BYTES - len(self._stderr_buf)
        if remaining > 0:
          self._stderr_buf.extend(chunk[:remaining])

    # Flush any final unterminated stdout line once stdout hits EOF.
    if self._stdout_fd is None and self._stdout_buf:
      raw_line = bytes(self._stdout_buf)
      self._stdout_buf.clear()
      parsed = self._parse_ndjson_line(raw_line)
      if parsed is not None:
        events.append(parsed)

    rc = self._proc.poll()
    if self._stdout_fd is None and self._stderr_fd is None:
      if rc is None:
        try:
          rc = self._proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
          self.cancel(grace_secs=0.2)
          rc = self._proc.returncode
      self._closed = True
      if not self._saw_terminal:
        if rc == 0 and self._saw_delta:
          events.append({"type": "done"})
        else:
          summary = self.stderr_summary()
          if summary:
            msg = f"Backend exited ({rc}): {summary}"
          else:
            msg = f"Backend exited with status {rc} without a response."
          events.append({"type": "error", "message": msg})
      return events, True

    return events, False

  def cancel(self, grace_secs: float = 0.5) -> None:
    """Cleanly terminates the child process group (`SIGTERM` -> `SIGKILL`).

    Args:
      grace_secs: Seconds to wait after `SIGTERM` before escalating to `SIGKILL`.

    Usage Example:
      client.cancel()
    """
    if self._closed:
      return
    try:
      pgid = os.getpgid(self._proc.pid)
    except OSError:
      pgid = None

    if self._proc.poll() is None:
      try:
        if pgid is not None:
          os.killpg(pgid, signal.SIGTERM)
        else:
          self._proc.terminate()
      except OSError:
        pass

      deadline = time.monotonic() + max(0.05, grace_secs)
      while time.monotonic() < deadline:
        if self._proc.poll() is not None:
          break
        time.sleep(0.02)

      if self._proc.poll() is None:
        try:
          if pgid is not None:
            os.killpg(pgid, signal.SIGKILL)
          else:
            self._proc.kill()
        except OSError:
          pass
      try:
        self._proc.wait(timeout=0.5)
      except subprocess.TimeoutExpired:
        pass

    self._close_stdout()
    self._close_stderr()
    self._closed = True
