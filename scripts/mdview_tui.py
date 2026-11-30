"""Flicker-free raw-TTY Markdown + Kitty HiDPI viewer, commenter, and Q&A drawer.

Uses synchronized terminal updates (`CSI ? 2026 h/l`) and alternate-screen mode
to scroll `mdcat` 24-bit typography alongside Kitty `U+10EEEE` virtual image
placements without mutating image-ID SGR foreground bits, while providing a
bottom-bar line commenter, `Ctrl+G` external Emacs editor support, configurable
TOML keybindings via `tui_keybindings`, an asynchronous docked Q&A drawer, and
exact Jetski review feedback export.

Usage Example:
  outcome = run_interactive_tui("/path/to/plan.md")
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import dataclasses
import enum
import os
import select
import shutil
import signal
import subprocess
import tempfile
import termios
import textwrap
import time
import tty
import uuid

import mdview
import mdview_ask_client
import mdview_config
import mdview_constants
import mdview_kitty
import mdview_qa_store
import mdview_review_store
import mdview_source_map
import tui_keybindings


class InputMode(enum.StrEnum):
  """Active keyboard interaction sub-mode inside the viewer."""

  NORMAL = "normal"
  COMMENT = "comment"
  SEARCH = "search"
  DRAWER = "drawer"
  ASK_DRAWER = "ask_drawer"
  ASK_INPUT = "ask_input"
  HELP = "help"


@dataclasses.dataclass(frozen=True)
class ExitOutcome:
  """Terminal outcome returned when the user exits the interactive viewer.

  Attributes:
    decision: Approval status (`comment_only`, `approved`, or `rejected`).
    feedback_text: Formatted Jetski review block (empty if no comments/decision).
    copy_to_clipboard: Whether `feedback_text` should be exported to clipboards.
    switch_to_picker: Whether the user pressed `o` to pick another file.
  """

  decision: mdview_review_store.ReviewStatus
  feedback_text: str
  copy_to_clipboard: bool
  switch_to_picker: bool = False


def write_all_fd(fd: int, data: bytes) -> None:
  """Writes all bytes in `data` to `fd`, looping across short POSIX writes.

  Args:
    fd: Open writable file descriptor (e.g., `/dev/tty`).
    data: Exact byte payload to transmit completely.

  Usage Example:
    write_all_fd(tty_fd, b"\\x1b[?2026h...\\x1b[?2026l")
  """
  view = memoryview(data)
  while view:
    try:
      written = os.write(fd, view)
    except InterruptedError:
      continue
    if written <= 0:
      break
    view = view[written:]


def resolve_comment_editor_cmd(
    emacs_client_script: str | None = None,
) -> list[str]:
  """Resolves the external TTY editor command for multi-line review comments.

  Prefers `MDVIEW_COMMENT_EDITOR`, then `~/scripts/emacs-client.sh` (fast
  `tty-server` Emacs daemon client), falling back to standalone `emacs -nw` or
  `vi`.

  Args:
    emacs_client_script: Optional override path for `emacs-client.sh`.

  Returns:
    Command argv prefix list to which the temporary comment file path is
    appended.

  Usage Example:
    cmd = resolve_comment_editor_cmd()
  """
  if editor_override := os.environ.get("MDVIEW_COMMENT_EDITOR"):
    return editor_override.split()

  client_script = (
      os.path.expanduser("~/scripts/emacs-client.sh")
      if emacs_client_script is None
      else emacs_client_script
  )
  if os.path.isfile(client_script) and os.access(client_script, os.X_OK):
    return [client_script]

  emacs_bin = shutil.which("emacs")
  if not emacs_bin and os.access(
      "/Applications/Emacs.app/Contents/MacOS/Emacs", os.X_OK
  ):
    emacs_bin = "/Applications/Emacs.app/Contents/MacOS/Emacs"
  editor_cmd = [emacs_bin or "vi"]
  if editor_cmd[0].endswith(("emacs", "Emacs")):
    editor_cmd.append("--no-window-system")
  return editor_cmd


def resolve_real_tty_path(
    stdio_fds: tuple[int, ...] = (0, 1, 2),
) -> str:
  """Returns the real slave PTY device path (e.g., `/dev/pts/42`) when available.

  Args:
    stdio_fds: File descriptors to inspect via `os.ttyname`.

  Returns:
    Concrete PTY path such as `/dev/pts/N`, or `/dev/tty` as fallback.

  Usage Example:
    tty_path = resolve_real_tty_path()
  """
  for fd in stdio_fds:
    try:
      if os.isatty(fd):
        name = os.ttyname(fd)
        if name and name != "/dev/tty":
          return name
    except OSError:
      continue
  return "/dev/tty"


def _default_external_editor(initial_text: str, source_line: int) -> str | None:
  """Opens user's Emacs client on a temp file to edit a comment or question."""
  del source_line
  cmd = resolve_comment_editor_cmd()
  fd, tmp_path = tempfile.mkstemp(prefix="mdview_comment_", suffix=".md")
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      f.write(initial_text)
    tty_path = resolve_real_tty_path()
    with open(tty_path, "rb+", buffering=0) as tty_file:
      res = subprocess.run(
          [*cmd, tmp_path],
          stdin=tty_file,
          stdout=tty_file,
          stderr=tty_file,
          check=False,
      )
    if res.returncode != 0:
      return None
    with open(tmp_path, encoding="utf-8") as f:
      return f.read().rstrip("\n")
  finally:
    try:
      os.unlink(tmp_path)
    except OSError:
      pass


# Governing: docs/openspec/specs/config/spec.md#req-0002
# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0001
# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0005
class ViewerController:
  """Pure state machine, Q&A coordinator, and frame renderer for `mdview`."""

  def __init__(
      self,
      filepath: str,
      document: mdview.RenderedDocument,
      reviews_dir: str | None = None,
      term_cols: int = 120,
      term_rows: int = 40,
      external_editor_fn: Callable[[str, int], str | None] | None = None,
      reload_fn: Callable[[int, int, float], mdview.RenderedDocument] | None = None,
      config: mdview_config.MdviewConfig | None = None,
      qa_dir: str | None = None,
      session_dir: str | None = None,
      ask_spawn_fn: Callable[
          [str, Mapping[str, object]], mdview_ask_client.AskSubprocessClient
      ]
      | None = None,
  ) -> None:
    """Initializes viewer state, restores draft reviews & Q&A threads, and binds keys.

    Args:
      filepath: Path to the Markdown document being viewed.
      document: Pre-rendered `RenderedDocument`.
      reviews_dir: Optional directory override for draft review JSON files.
      term_cols: Initial terminal width in character cells.
      term_rows: Initial terminal height in character cells.
      external_editor_fn: Optional callback `(initial_text, line_num) -> edited`.
      reload_fn: Optional callback `(prose_cols, diagram_cols, zoom) -> doc`.
      config: Optional pre-loaded `MdviewConfig` (defaults to built-in defaults).
      qa_dir: Optional directory override for Q&A thread sidecar JSON files.
      session_dir: Optional detected external agent artifact session directory.
      ask_spawn_fn: Optional spawner override for testing `MDVIEW_ASK_CMD`.
    """
    self.filepath = filepath
    self.document = document
    self.reviews_dir = reviews_dir
    self.qa_dir = qa_dir
    self.session_dir = session_dir
    self.term_cols = max(mdview_constants.MIN_COLUMNS, term_cols)
    self.term_rows = max(8, term_rows)
    self.external_editor_fn = external_editor_fn or _default_external_editor
    self.reload_fn = reload_fn
    self.diagram_zoom: float = 1.0

    self.config = (
        config
        if config is not None
        else mdview_config.MdviewConfig(
            config_path=None,
            keymap=tui_keybindings.KeymapResolver(
                mdview_config.DEFAULT_KEYBINDING_SCHEMA
            ).resolve(None)[0],
            ask=mdview_config.AskSettings(
                command=os.environ.get(mdview_config.ASK_CMD_ENV_VAR, "").strip()
                or None
            ),
            warnings=(),
        )
    )
    self.dispatcher = tui_keybindings.KeyActionDispatcher(self.config.keymap)
    self._ask_spawn_fn = ask_spawn_fn or mdview_ask_client.AskSubprocessClient.spawn

    self.state, self.file_changed_since_draft = (
        mdview_review_store.load_review_state(filepath, reviews_dir=reviews_dir)
    )
    self.qa_store: mdview_qa_store.QaDocumentStore = (
        mdview_qa_store.load_qa_store(filepath, qa_dir=qa_dir)
    )

    self.mode: InputMode = InputMode.NORMAL
    self.raw_mode: bool = False
    self.input_buffer: str = ""
    self.input_cursor: int = 0
    self.comment_target_line: int = 1
    self.search_query: str = ""
    self.drawer_index: int = 0

    # Q&A drawer state & FIFO queue
    self.ask_thread_index: int = max(0, len(self.qa_store.threads) - 1)
    self.ask_scroll_top: int = 0
    self.ask_drawer_expanded: bool = False
    self.ask_index_view: bool = False
    self.ask_index_cursor: int = max(0, len(self.qa_store.threads) - 1)
    self.ask_input_target_thread_id: str | None = None
    self.ask_input_anchor_line: int = 1
    self.ask_input_return_mode: InputMode = InputMode.NORMAL
    self._ask_queue: list[tuple[str, str]] = []
    self._active_ask_client: mdview_ask_client.AskSubprocessClient | None = None
    self._active_ask_target: tuple[str, str] | None = None
    self.unread_ask_answers: int = 0
    self._pre_ask_scroll_top: int | None = None

    warn_msg = ""
    if self.config.warnings:
      first = self.config.warnings[0]
      cfg_src = f" ({self.config.config_path})" if self.config.config_path else ""
      extra = (
          f" (+{len(self.config.warnings) - 1} more)"
          if len(self.config.warnings) > 1
          else ""
      )
      warn_msg = f"Config warning{cfg_src}: {first.message}{extra}"

    if self.file_changed_since_draft and warn_msg:
      self.flash_message = (
          f"File updated since saved draft (X:clear) | {warn_msg}"
      )
    elif self.file_changed_since_draft:
      self.flash_message = (
          "File updated since saved draft (press X to clear old comments)"
      )
    else:
      self.flash_message = warn_msg

    self.needs_image_reupload: bool = True
    self._clamp_positions()

  # --- Public Q&A session properties & async polling ---

  @property
  def ask_in_flight(self) -> bool:
    """Returns `True` when a Q&A backend subprocess is actively running."""
    return (
        self._active_ask_client is not None
        and not self._active_ask_client.is_closed
    )

  @property
  def ask_queued_count(self) -> int:
    """Returns the number of turns waiting in the FIFO Q&A queue."""
    return len(self._ask_queue)

  def ask_poll_fds(self) -> list[int]:
    """Returns active backend subprocess pipe FDs for `select.select`."""
    if self._active_ask_client is None:
      return []
    return self._active_ask_client.poll_fds()

  def _persist_qa(self) -> None:
    """Atomically saves Q&A threads to the separate Q&A sidecar file."""
    mdview_qa_store.save_qa_store(self.qa_store, qa_dir=self.qa_dir)

  def _active_qa_thread(self) -> mdview_qa_store.QaThread | None:
    """Returns the currently selected `QaThread`, or `None` if empty."""
    if not self.qa_store.threads:
      return None
    self.ask_thread_index = max(
        0, min(len(self.qa_store.threads) - 1, self.ask_thread_index)
    )
    return self.qa_store.threads[self.ask_thread_index]

  def _find_turn(
      self, thread_id: str, turn_id: str
  ) -> tuple[mdview_qa_store.QaThread | None, mdview_qa_store.QaTurn | None]:
    thread = self.qa_store.get_thread_by_id(thread_id)
    if thread is None:
      return None, None
    for turn in thread.turns:
      if turn.turn_id == turn_id:
        return thread, turn
    return thread, None

  def _ask_drawer_height(self) -> int:
    """Calculates docked Q&A drawer row count while retaining >= 3 doc rows."""
    pct = (
        self.config.ask.expanded_height_pct
        if self.ask_drawer_expanded
        else self.config.ask.compact_height_pct
    )
    desired = max(4, round(self.term_rows * pct / 100))
    # Reserve at least 3 document rows + 1 separator + 1 status bar (+ 1 input).
    reserved = 6 if self.mode == InputMode.ASK_INPUT else 5
    max_drawer = max(3, self.term_rows - reserved)
    return min(desired, max_drawer)

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
  def _launch_turn(self, thread_id: str, turn_id: str) -> None:
    """Spawns the configured `MDVIEW_ASK_CMD` for `(thread_id, turn_id)`."""
    thread, turn = self._find_turn(thread_id, turn_id)
    if thread is None or turn is None:
      self._dequeue_next_turn()
      return

    cmd = self.config.ask.command
    try:
      mdview_ask_client.parse_backend_command(cmd)
    except mdview_ask_client.AskBackendError as exc:
      turn.status = mdview_qa_store.QaTurnStatus.ERROR
      turn.error_message = str(exc)
      turn.completed_at = time.time()
      self._persist_qa()
      self._dequeue_next_turn()
      return

    excerpt = mdview_qa_store.extract_bounded_excerpt(
        self.document.raw_lines,
        anchor_line=thread.anchor_line,
        max_lines=self.config.ask.max_excerpt_lines,
    )
    # Build thread-scoped history at dequeue time so turn k sees turn k-1!
    history = thread.completed_history(
        max_turns=self.config.ask.max_history_turns,
        exclude_turn_id=turn.turn_id,
    )
    payload = mdview_ask_client.build_ask_request_payload(
        thread_id=thread.thread_id,
        filepath=self.filepath,
        line=thread.anchor_line,
        excerpt=excerpt,
        question=turn.question,
        mode=turn.mode,
        session_dir=self.session_dir,
        history=history,
    )
    turn.status = mdview_qa_store.QaTurnStatus.STREAMING
    turn.status_message = f"Running ({turn.mode})…"
    thread.updated_at = time.time()
    self._persist_qa()

    assert cmd is not None
    try:
      client = self._ask_spawn_fn(cmd, payload)
    except mdview_ask_client.AskBackendError as exc:
      turn.status = mdview_qa_store.QaTurnStatus.ERROR
      turn.error_message = str(exc)
      turn.status_message = ""
      turn.completed_at = time.time()
      self._active_ask_client = None
      self._active_ask_target = None
      self._persist_qa()
      self._dequeue_next_turn()
      return

    self._active_ask_client = client
    self._active_ask_target = (thread_id, turn_id)

  def _dequeue_next_turn(self) -> None:
    """Starts the next `QUEUED` turn in FIFO order if idle."""
    if self.ask_in_flight:
      return
    while self._ask_queue:
      next_tid, next_turn_id = self._ask_queue.pop(0)
      _, turn = self._find_turn(next_tid, next_turn_id)
      if turn is not None and turn.status == mdview_qa_store.QaTurnStatus.QUEUED:
        self._launch_turn(next_tid, next_turn_id)
        return

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  def submit_question(
      self,
      raw_question: str,
      anchor_line: int,
      target_thread_id: str | None = None,
  ) -> mdview_qa_store.QaTurn | None:
    """Submits or enqueues a question in `fast` or `deep` (`!` prefix) mode.

    Args:
      raw_question: Raw user prompt text (optional leading `!` for deep mode).
      anchor_line: 1-based raw source line for new threads.
      target_thread_id: Existing thread ID for follow-up, or `None` to create
        a new thread.

    Returns:
      Created `QaTurn`, or `None` if trimmed text is empty / `!`-only.

    Usage Example:
      turn = ctrl.submit_question("!Why is this async?", anchor_line=42)
    """
    if anchor_line < 1:
      return None
    stripped = raw_question.strip()
    if stripped.startswith("!"):
      ask_mode = "deep"
      question = stripped[1:].strip()
    else:
      ask_mode = "fast"
      question = stripped
    if not question:
      return None

    thread: mdview_qa_store.QaThread | None = None
    if target_thread_id is not None:
      thread = self.qa_store.get_thread_by_id(target_thread_id)
    if thread is None:
      thread = self.qa_store.create_thread(anchor_line=anchor_line)

    turn = mdview_qa_store.QaTurn(
        turn_id=f"trn_{uuid.uuid4().hex[:10]}",
        question=question,
        mode=ask_mode,
        status=mdview_qa_store.QaTurnStatus.QUEUED,
    )
    thread.turns.append(turn)
    thread.updated_at = time.time()
    self.ask_thread_index = self.qa_store.threads.index(thread)
    self.ask_index_cursor = self.ask_thread_index
    self.ask_index_view = False
    self._persist_qa()

    if self.ask_in_flight:
      self._ask_queue.append((thread.thread_id, turn.turn_id))
      self.flash_message = f"Queued question on L{thread.anchor_line} (+{len(self._ask_queue)})"
    else:
      self._launch_turn(thread.thread_id, turn.turn_id)
    return turn

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
  def receive_ask_event(self, event: Mapping[str, object]) -> None:
    """Applies one parsed NDJSON backend event to the active streaming turn.

    Args:
      event: Parsed NDJSON dictionary (`status`, `delta`, `done`, or `error`).

    Usage Example:
      ctrl.receive_ask_event({"type": "delta", "text": "Because..."})
    """
    if self._active_ask_target is None:
      return
    tid, turn_id = self._active_ask_target
    thread, turn = self._find_turn(tid, turn_id)
    if thread is None or turn is None:
      return

    ev_type = event.get("type")
    if ev_type == "status":
      turn.status_message = str(event.get("message", "")).strip()
      return
    if ev_type == "delta":
      turn.answer += str(event.get("text", ""))
      thread.updated_at = time.time()
      return
    if ev_type == "done":
      final_ans = str(event.get("answer", ""))
      if not turn.answer and final_ans:
        turn.answer = final_ans
      raw_meta = event.get("metadata")
      if isinstance(raw_meta, dict):
        turn.metadata = dict(raw_meta)
      turn.status = mdview_qa_store.QaTurnStatus.DONE
      turn.status_message = ""
      turn.completed_at = time.time()
      thread.updated_at = time.time()
      if self.mode not in (InputMode.ASK_DRAWER, InputMode.ASK_INPUT):
        self.unread_ask_answers += 1
      self._finalize_active_slot()
      return
    if ev_type == "error":
      turn.error_message = str(event.get("message", "Unknown backend error."))
      turn.status = mdview_qa_store.QaTurnStatus.ERROR
      turn.status_message = ""
      turn.completed_at = time.time()
      thread.updated_at = time.time()
      if self.mode not in (InputMode.ASK_DRAWER, InputMode.ASK_INPUT):
        self.unread_ask_answers += 1
      self._finalize_active_slot()

  def _finalize_active_slot(self) -> None:
    """Releases the active client slot, persists, and starts the next queued turn."""
    if self._active_ask_client is not None and not self._active_ask_client.is_closed:
      self._active_ask_client.cancel(grace_secs=0.1)
    self._active_ask_client = None
    self._active_ask_target = None
    self._persist_qa()
    self._dequeue_next_turn()

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  def poll_ask_events(self) -> bool:
    """Drains available events from the active Q&A subprocess without blocking.

    Returns:
      `True` if any events were processed or state changed.

    Usage Example:
      changed = ctrl.poll_ask_events()
    """
    active_client = self._active_ask_client
    if active_client is None:
      return False
    events, finished = active_client.drain_events()
    changed = bool(events) or finished
    for ev in events:
      if self._active_ask_client is not active_client:
        break
      self.receive_ask_event(ev)
    if (
        finished
        and self._active_ask_client is active_client
        and self._active_ask_target is not None
    ):
      # Safety fallback if finished without a terminal event in `events`.
      self.receive_ask_event({"type": "error", "message": "Backend ended unexpectedly."})
    return changed

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  def cancel_inflight_ask(self, *, advance_queue: bool = True) -> bool:
    """Cancels the active Q&A stream, preserves partial text, and advances queue.

    Args:
      advance_queue: Whether to dequeue the next queued turn immediately.

    Returns:
      `True` if an active turn was canceled, `False` if idle.

    Usage Example:
      ctrl.cancel_inflight_ask()
    """
    if self._active_ask_client is None or self._active_ask_target is None:
      return False
    tid, turn_id = self._active_ask_target
    self._active_ask_client.cancel()
    self._active_ask_client = None
    self._active_ask_target = None
    thread, turn = self._find_turn(tid, turn_id)
    if thread is not None and turn is not None:
      turn.status = mdview_qa_store.QaTurnStatus.CANCELED
      turn.status_message = ""
      turn.completed_at = time.time()
      thread.updated_at = time.time()
    self._persist_qa()
    if advance_queue:
      self._dequeue_next_turn()
    return True

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  def shutdown_ask(self) -> None:
    """Terminates any active backend process and marks unfinished turns canceled."""
    if self._active_ask_client is not None:
      self._active_ask_client.cancel()
      self._active_ask_client = None
    if self._active_ask_target is not None:
      tid, turn_id = self._active_ask_target
      _, turn = self._find_turn(tid, turn_id)
      if turn is not None and turn.status == mdview_qa_store.QaTurnStatus.STREAMING:
        turn.status = mdview_qa_store.QaTurnStatus.CANCELED
        turn.status_message = ""
        turn.completed_at = time.time()
      self._active_ask_target = None
    for q_tid, q_turn_id in self._ask_queue:
      _, turn = self._find_turn(q_tid, q_turn_id)
      if turn is not None and turn.status == mdview_qa_store.QaTurnStatus.QUEUED:
        turn.status = mdview_qa_store.QaTurnStatus.CANCELED
        turn.completed_at = time.time()
    self._ask_queue.clear()
    self._persist_qa()

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0005
  def clear_all_qa(self) -> None:
    """Cancels active/queued Q&A work and clears all Q&A threads (keeps reviews)."""
    if self._active_ask_client is not None:
      self._active_ask_client.cancel()
      self._active_ask_client = None
    self._active_ask_target = None
    self._ask_queue.clear()
    self.qa_store.threads.clear()
    self.ask_thread_index = 0
    self.ask_scroll_top = 0
    self.ask_index_view = False
    self.unread_ask_answers = 0
    mdview_qa_store.clear_qa_store(self.filepath, qa_dir=self.qa_dir)

  # --- Core document & layout helpers ---

  def active_lines(self) -> tuple[str, ...]:
    """Returns either rendered viewport lines or raw Markdown lines."""
    if self.raw_mode:
      sgr = mdview_constants.DRACULA_SGR
      return tuple(
          f"{sgr['fg']}{line}{sgr['reset']}" for line in self.document.raw_lines
      )
    return self.document.lines

  def current_source_line(self) -> int:
    """Returns the 1-based raw source line mapped to the current caret row."""
    if self.raw_mode:
      total = max(1, len(self.document.raw_lines))
      return max(1, min(total, self.state.cursor_row + 1))
    if not self.document.source_lines:
      return 1
    idx = max(0, min(len(self.document.source_lines) - 1, self.state.cursor_row))
    return self.document.source_lines[idx]

  def _collapse_span_for_row(
      self, row_idx: int
  ) -> mdview_source_map.CollapseSpan | None:
    """Returns the diagram `CollapseSpan` covering `row_idx` in rendered mode."""
    if self.raw_mode:
      return None
    for span in self.document.collapse_spans:
      if span.start_row <= row_idx < span.end_row:
        return span
    return None

  def _comments_for_row(
      self, row_idx: int, src_line: int
  ) -> list[tuple[int, str]]:
    """Returns sorted `(line_no, comment)` pairs covering `row_idx`."""
    if (span := self._collapse_span_for_row(row_idx)) is not None:
      hi = (
          span.end_source_line
          if span.end_source_line >= span.source_line
          else span.source_line
      )
      return sorted(
          (ln, txt)
          for ln, txt in self.state.comments.items()
          if span.source_line <= ln <= hi
      )
    if (txt := self.state.comments.get(src_line)) is not None:
      return [(src_line, txt)]
    return []

  def _has_qa_for_row(self, row_idx: int, src_line: int) -> bool:
    """Returns `True` if any Q&A thread anchors to `row_idx`'s source line(s)."""
    anchors = self.qa_store.anchor_lines()
    if not anchors:
      return False
    if (span := self._collapse_span_for_row(row_idx)) is not None:
      hi = (
          span.end_source_line
          if span.end_source_line >= span.source_line
          else span.source_line
      )
      return any(span.source_line <= ln <= hi for ln in anchors)
    return src_line in anchors

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0001
  def viewport_height(self) -> int:
    """Calculates available document viewport rows above the bottom bars."""
    if self.mode == InputMode.DRAWER:
      drawer_rows = min(8, max(3, len(self.state.comments) + 1))
      return max(3, self.term_rows - drawer_rows - 2)
    if self.mode in (InputMode.ASK_DRAWER, InputMode.ASK_INPUT):
      drawer_rows = self._ask_drawer_height()
      extra_input = 1 if self.mode == InputMode.ASK_INPUT else 0
      return max(3, self.term_rows - drawer_rows - extra_input - 2)
    src_line = self.current_source_line()
    has_preview = (
        self.mode in (InputMode.COMMENT, InputMode.SEARCH)
        or bool(self._comments_for_row(self.state.cursor_row, src_line))
        or bool(self.flash_message)
    )
    footer_rows = 3 if has_preview else 2
    return max(3, self.term_rows - footer_rows)

  def _clamp_positions(self) -> None:
    """Clamps `cursor_row` and `scroll_top` within active document bounds."""
    lines = self.active_lines()
    max_row = max(0, len(lines) - 1)
    self.state.cursor_row = max(0, min(max_row, self.state.cursor_row))
    vis = self.viewport_height()
    if self.state.cursor_row < self.state.scroll_top:
      self.state.scroll_top = self.state.cursor_row
    elif self.state.cursor_row >= self.state.scroll_top + vis:
      self.state.scroll_top = self.state.cursor_row - vis + 1
    max_scroll = max(0, len(lines) - vis)
    self.state.scroll_top = max(0, min(max_scroll, self.state.scroll_top))

  def _persist(self) -> None:
    """Saves draft review state atomically to disk."""
    mdview_review_store.save_review_state(
        self.state, reviews_dir=self.reviews_dir
    )

  def _layout_column_budgets(self) -> tuple[int, int]:
    """Computes `(prose_cols, diagram_cols)` for current terminal dimensions."""
    avail_cols = max(
        mdview_constants.MIN_COLUMNS,
        self.term_cols - mdview_constants.GUTTER_WIDTH,
    )
    prose_cols = min(mdview_constants.DEFAULT_MAX_COLUMNS, avail_cols)
    diagram_cols = max(mdview_constants.MIN_COLUMNS, avail_cols - 2)
    return prose_cols, diagram_cols

  def _reload_document(self) -> None:
    """Re-renders the document at current layout budgets and diagram zoom."""
    if self.reload_fn is None:
      return
    target_src = self.current_source_line()
    prose_cols, diagram_cols = self._layout_column_budgets()
    self.document = self.reload_fn(prose_cols, diagram_cols, self.diagram_zoom)
    self._jump_to_source_line(target_src)
    self.needs_image_reupload = True

  def resize(self, new_cols: int, new_rows: int) -> None:
    """Updates terminal dimensions and re-renders prose and diagram sizing."""
    prev_cols = self.term_cols
    prev_rows = self.term_rows
    self.term_cols = max(mdview_constants.MIN_COLUMNS, new_cols)
    self.term_rows = max(8, new_rows)
    if self.reload_fn is not None and (
        self.term_cols != prev_cols or self.term_rows != prev_rows
    ):
      self._reload_document()
    self._clamp_positions()

  def _jump_to_source_line(self, target_line: int) -> None:
    """Moves `cursor_row` to the first viewport row matching `target_line`."""
    if self.raw_mode:
      self.state.cursor_row = max(0, target_line - 1)
      self._clamp_positions()
      return
    for span in self.document.collapse_spans:
      hi = (
          span.end_source_line
          if span.end_source_line >= span.source_line
          else span.source_line
      )
      if span.source_line <= target_line <= hi:
        self.state.cursor_row = span.start_row
        self._clamp_positions()
        return
    for idx, src_line in enumerate(self.document.source_lines):
      if src_line >= target_line:
        self.state.cursor_row = idx
        self._clamp_positions()
        return
    self.state.cursor_row = max(0, len(self.document.lines) - 1)
    self._clamp_positions()

  def _jump_comment(self, forward: bool) -> None:
    """Jumps caret to the next or previous commented source line."""
    if not self.state.comments:
      self.flash_message = "No comments recorded yet (press c to add one)"
      return
    sorted_lines = sorted(self.state.comments)
    cur = self.current_source_line()
    cur_lo = cur
    cur_hi = cur
    if (span := self._collapse_span_for_row(self.state.cursor_row)) is not None:
      cur_lo = span.source_line
      cur_hi = (
          span.end_source_line
          if span.end_source_line >= span.source_line
          else span.source_line
      )
    if forward:
      for line_no in sorted_lines:
        if line_no > cur_hi:
          self._jump_to_source_line(line_no)
          return
      self._jump_to_source_line(sorted_lines[0])
    else:
      for line_no in reversed(sorted_lines):
        if line_no < cur_lo:
          self._jump_to_source_line(line_no)
          return
      self._jump_to_source_line(sorted_lines[-1])

  def _run_search(self, forward: bool) -> None:
    """Moves caret to the next or previous case-insensitive match."""
    if not self.search_query:
      return
    lines = self.active_lines()
    total = len(lines)
    if total == 0:
      return
    needle = self.search_query.lower()
    step = 1 if forward else -1
    for offset in range(1, total + 1):
      idx = (self.state.cursor_row + offset * step) % total
      plain = mdview_source_map.strip_terminal_escapes(lines[idx]).lower()
      if needle in plain:
        self.state.cursor_row = idx
        self._clamp_positions()
        self.flash_message = f"/{self.search_query}"
        return
    self.flash_message = f"Pattern not found: {self.search_query}"

  def _open_external_comment_editor(self, initial_text: str, line_no: int) -> None:
    """Invokes external Emacs editor and updates comment on `line_no`."""
    edited = self.external_editor_fn(initial_text, line_no)
    self.mode = InputMode.NORMAL
    self.needs_image_reupload = True
    if edited is None:
      self.flash_message = "External comment edit cancelled"
      return
    if edited.strip():
      self.state.comments[line_no] = edited.strip()
      self.flash_message = f"Saved comment on L{line_no}"
    else:
      self.state.comments.pop(line_no, None)
      self.flash_message = f"Removed empty comment on L{line_no}"
    self._persist()

  def _snapshot_scroll_before_ask(self) -> None:
    """Snapshots `scroll_top` before opening the Q&A drawer from normal mode."""
    if self.mode == InputMode.NORMAL and self._pre_ask_scroll_top is None:
      self._pre_ask_scroll_top = self.state.scroll_top

  def _close_ask_to_normal(self, *, restore_scroll: bool = True) -> None:
    """Closes the Q&A drawer to `NORMAL` mode and optionally restores scroll."""
    self.ask_index_view = False
    self.mode = InputMode.NORMAL
    saved = self._pre_ask_scroll_top
    self._pre_ask_scroll_top = None
    if restore_scroll and saved is not None:
      max_scroll = max(0, len(self.active_lines()) - self.viewport_height())
      self.state.scroll_top = max(0, min(max_scroll, saved))
    self._clamp_positions()

  def _scroll_ask_to_latest_turn(self) -> None:
    """Positions Q&A drawer scroll at the start of the active thread's newest turn."""
    thread = self._active_qa_thread()
    if thread is None:
      self.ask_scroll_top = 0
      return
    _, turn_starts = self._build_ask_thread_render_lines(thread, self.term_cols)
    self.ask_scroll_top = turn_starts[-1] if turn_starts else 0

  def _open_ask_input(
      self,
      *,
      target_thread_id: str | None,
      anchor_line: int,
      return_mode: InputMode,
  ) -> None:
    """Validates backend configuration and transitions into `ASK_INPUT` mode."""
    try:
      mdview_ask_client.parse_backend_command(self.config.ask.command)
    except mdview_ask_client.AskBackendError as exc:
      self.flash_message = str(exc)
      return
    self._snapshot_scroll_before_ask()
    if target_thread_id is not None:
      for idx, thr in enumerate(self.qa_store.threads):
        if thr.thread_id == target_thread_id:
          self.ask_thread_index = idx
          self.ask_index_cursor = idx
          break
    self.ask_input_target_thread_id = target_thread_id
    self.ask_input_anchor_line = anchor_line
    self.ask_input_return_mode = return_mode
    self.input_buffer = ""
    self.input_cursor = 0
    self.unread_ask_answers = 0
    self.mode = InputMode.ASK_INPUT
    self._clamp_positions()

  def _build_ask_thread_render_lines(
      self, thread: mdview_qa_store.QaThread, width: int
  ) -> tuple[list[str], list[int]]:
    """Renders wrapped display lines for `thread` plus 0-based turn start rows."""
    sgr = mdview_constants.DRACULA_SGR
    wrap_w = max(20, width - 4)
    rows: list[str] = []
    turn_starts: list[int] = []
    for idx, turn in enumerate(thread.turns, start=1):
      turn_starts.append(len(rows))
      status_color = {
          mdview_qa_store.QaTurnStatus.DONE: sgr["green"],
          mdview_qa_store.QaTurnStatus.STREAMING: sgr["cyan"],
          mdview_qa_store.QaTurnStatus.QUEUED: sgr["yellow"],
          mdview_qa_store.QaTurnStatus.CANCELED: sgr["orange"],
          mdview_qa_store.QaTurnStatus.ERROR: sgr["red"],
      }.get(turn.status, sgr["fg"])
      status_extra = f" — {turn.status_message}" if turn.status_message else ""
      header = (
          f" {sgr['bold_purple']}Q{idx} [{turn.mode}]{sgr['reset']} "
          f"{status_color}[{turn.status.value}{status_extra}]{sgr['reset']}"
      )
      rows.append(header)
      for q_line in turn.question.splitlines() or [""]:
        for wrapped in textwrap.wrap(q_line, width=wrap_w) or [""]:
          rows.append(f"  {sgr['yellow']}> {wrapped}{sgr['reset']}")
      if turn.answer:
        for a_line in turn.answer.splitlines():
          if not a_line.strip():
            rows.append("")
          else:
            for wrapped in textwrap.wrap(a_line, width=wrap_w) or [""]:
              rows.append(f"  {sgr['fg']}{wrapped}{sgr['reset']}")
      if turn.error_message:
        for wrapped in textwrap.wrap(turn.error_message, width=wrap_w) or [""]:
          rows.append(f"  {sgr['red']}! {wrapped}{sgr['reset']}")
      if idx < len(thread.turns):
        rows.append(f" {sgr['comment']}{'·' * min(wrap_w, 40)}{sgr['reset']}")
    return rows, turn_starts

  def _handle_readline_chord(self, chord: tui_keybindings.KeyChord) -> None:
    """Applies Emacs-style line-editing keystrokes to `input_buffer`."""
    c_str = chord.canonical()
    if c_str == "Backspace":
      if self.input_cursor > 0:
        self.input_buffer = (
            self.input_buffer[: self.input_cursor - 1]
            + self.input_buffer[self.input_cursor :]
        )
        self.input_cursor -= 1
      return
    if c_str in ("Delete", "C-d"):
      if self.input_cursor < len(self.input_buffer):
        self.input_buffer = (
            self.input_buffer[: self.input_cursor]
            + self.input_buffer[self.input_cursor + 1 :]
        )
      return
    if c_str in ("Left", "C-b"):
      self.input_cursor = max(0, self.input_cursor - 1)
      return
    if c_str in ("Right", "C-f"):
      self.input_cursor = min(len(self.input_buffer), self.input_cursor + 1)
      return
    if c_str in ("Home", "C-a"):
      self.input_cursor = 0
      return
    if c_str in ("End", "C-e"):
      self.input_cursor = len(self.input_buffer)
      return
    if c_str == "C-k":
      self.input_buffer = self.input_buffer[: self.input_cursor]
      return
    if c_str == "C-u":
      self.input_buffer = self.input_buffer[self.input_cursor :]
      self.input_cursor = 0
      return
    if c_str == "C-w":
      left = self.input_buffer[: self.input_cursor].rstrip()
      cut_idx = left.rfind(" ")
      new_pos = 0 if cut_idx < 0 else cut_idx + 1
      self.input_buffer = (
          self.input_buffer[:new_pos] + self.input_buffer[self.input_cursor :]
      )
      self.input_cursor = new_pos
      return
    if c_str == "Space":
      ch = " "
    elif not chord.ctrl and not chord.meta and not chord.shift and len(chord.key) == 1 and chord.key.isprintable():
      ch = chord.key
    else:
      return
    self.input_buffer = (
        self.input_buffer[: self.input_cursor]
        + ch
        + self.input_buffer[self.input_cursor :]
    )
    self.input_cursor += 1

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
  def handle_key(
      self, key: str | tui_keybindings.KeyChord | tui_keybindings.MouseEvent
  ) -> ExitOutcome | None:
    """Processes one decoded key chord or mouse event via `KeyActionDispatcher`.

    Args:
      key: `KeyChord`, `MouseEvent`, or legacy token string (`"j"`, `"ESC"`, etc.).

    Returns:
      `ExitOutcome` when exiting the viewer, or `None` to continue rendering.

    Usage Example:
      outcome = ctrl.handle_key("j")
    """
    ev_in = tui_keybindings.coerce_input_token(key)
    if isinstance(ev_in, tui_keybindings.MouseEvent):
      if ev_in.button == 64:
        self.state.cursor_row -= 3
        self.state.scroll_top -= 3
        self._clamp_positions()
      elif ev_in.button == 65:
        self.state.cursor_row += 3
        self.state.scroll_top += 3
        self._clamp_positions()
      elif ev_in.button == 0 and ev_in.kind == "M" and self.mode == InputMode.NORMAL:
        clicked_idx = self.state.scroll_top + (ev_in.row - 1)
        if 0 <= clicked_idx < len(self.active_lines()):
          self.state.cursor_row = clicked_idx
          self._clamp_positions()
      return None

    chord = ev_in

    # --- COMMENT mode ---
    if self.mode == InputMode.COMMENT:
      act = self.dispatcher.resolve_action("comment", chord)
      if act is not None:
        if act.action_id == "external_editor":
          self._open_external_comment_editor(
              self.input_buffer, self.comment_target_line
          )
          return None
        if act.action_id == "submit":
          cleaned = self.input_buffer.strip()
          if cleaned:
            self.state.comments[self.comment_target_line] = cleaned
            self.flash_message = f"Saved comment on L{self.comment_target_line}"
          else:
            self.state.comments.pop(self.comment_target_line, None)
            self.flash_message = f"Cleared comment on L{self.comment_target_line}"
          self.mode = InputMode.NORMAL
          self._persist()
          return None
        if act.action_id == "cancel":
          self.mode = InputMode.NORMAL
          self.flash_message = ""
          return None
      self._handle_readline_chord(chord)
      return None

    # --- SEARCH mode ---
    if self.mode == InputMode.SEARCH:
      act = self.dispatcher.resolve_action("search", chord)
      if act is not None:
        if act.action_id == "submit":
          self.search_query = self.input_buffer.strip()
          self.mode = InputMode.NORMAL
          self._run_search(forward=True)
          return None
        if act.action_id == "cancel":
          self.mode = InputMode.NORMAL
          return None
      self._handle_readline_chord(chord)
      return None

    # --- ASK_INPUT mode ---
    if self.mode == InputMode.ASK_INPUT:
      act = self.dispatcher.resolve_action("ask_input", chord)
      if act is not None:
        if act.action_id == "external_editor":
          edited = self.external_editor_fn(
              self.input_buffer, self.ask_input_anchor_line
          )
          self.needs_image_reupload = True
          if edited is None:
            if self.qa_store.threads:
              self.mode = InputMode.ASK_DRAWER
              self._clamp_positions()
            else:
              self._close_ask_to_normal(restore_scroll=True)
            self.flash_message = "Question edit cancelled"
            return None
          turn = self.submit_question(
              edited,
              anchor_line=self.ask_input_anchor_line,
              target_thread_id=self.ask_input_target_thread_id,
          )
          if turn is not None or self.qa_store.threads:
            self.mode = InputMode.ASK_DRAWER
            self._scroll_ask_to_latest_turn()
            self._clamp_positions()
          else:
            self._close_ask_to_normal(restore_scroll=True)
          return None
        if act.action_id == "submit":
          turn = self.submit_question(
              self.input_buffer,
              anchor_line=self.ask_input_anchor_line,
              target_thread_id=self.ask_input_target_thread_id,
          )
          self.input_buffer = ""
          self.input_cursor = 0
          if turn is not None or self.qa_store.threads:
            self.mode = InputMode.ASK_DRAWER
            self._scroll_ask_to_latest_turn()
            self._clamp_positions()
          else:
            self._close_ask_to_normal(restore_scroll=True)
          return None
        if act.action_id == "cancel":
          self.input_buffer = ""
          self.input_cursor = 0
          if self.qa_store.threads:
            self.mode = InputMode.ASK_DRAWER
            self._clamp_positions()
          else:
            self._close_ask_to_normal(restore_scroll=True)
          return None
      self._handle_readline_chord(chord)
      return None

    # --- HELP mode ---
    if self.mode == InputMode.HELP:
      act = self.dispatcher.resolve_action("help", chord)
      if act is not None and act.action_id == "close":
        self.mode = InputMode.NORMAL
        self.needs_image_reupload = True
      return None

    # --- COMMENTS_DRAWER mode ---
    if self.mode == InputMode.DRAWER:
      sorted_lines = sorted(self.state.comments)
      act = self.dispatcher.resolve_action("comments_drawer", chord)
      if act is None:
        return None
      aid = act.action_id
      if aid == "close":
        self.mode = InputMode.NORMAL
      elif aid == "select_next" and sorted_lines:
        self.drawer_index = min(len(sorted_lines) - 1, self.drawer_index + 1)
      elif aid == "select_prev" and sorted_lines:
        self.drawer_index = max(0, self.drawer_index - 1)
      elif aid == "jump" and sorted_lines:
        target = sorted_lines[min(self.drawer_index, len(sorted_lines) - 1)]
        self.mode = InputMode.NORMAL
        self._jump_to_source_line(target)
      elif aid == "edit" and sorted_lines:
        target = sorted_lines[min(self.drawer_index, len(sorted_lines) - 1)]
        self._jump_to_source_line(target)
        self.comment_target_line = target
        existing = self.state.comments.get(target, "")
        self.input_buffer = existing
        self.input_cursor = len(existing)
        self.mode = InputMode.COMMENT
      elif aid == "external_editor" and sorted_lines:
        target = sorted_lines[min(self.drawer_index, len(sorted_lines) - 1)]
        self._jump_to_source_line(target)
        existing = self.state.comments.get(target, "")
        self._open_external_comment_editor(existing, target)
      elif aid == "open_raw" and sorted_lines:
        target = sorted_lines[min(self.drawer_index, len(sorted_lines) - 1)]
        self.mode = InputMode.NORMAL
        self.raw_mode = True
        self._jump_to_source_line(target)
        self.flash_message = f"Raw Markdown view (L{target})"
      elif aid == "delete" and sorted_lines:
        target = sorted_lines[min(self.drawer_index, len(sorted_lines) - 1)]
        self.state.comments.pop(target, None)
        self.drawer_index = max(0, self.drawer_index - 1)
        self._persist()
        if not self.state.comments:
          self.mode = InputMode.NORMAL
      return None

    # --- ASK_DRAWER mode ---
    if self.mode == InputMode.ASK_DRAWER:
      act = self.dispatcher.resolve_action("ask_drawer", chord)
      if act is None:
        return None
      aid = act.action_id
      thread = self._active_qa_thread()
      body_rows = max(1, self._ask_drawer_height() - 1)

      if aid == "close":
        self._close_ask_to_normal(restore_scroll=True)
      elif aid == "toggle_height":
        self.ask_drawer_expanded = not self.ask_drawer_expanded
        self._clamp_positions()
      elif aid == "toggle_thread_index":
        self.ask_index_view = not self.ask_index_view
        self.ask_index_cursor = self.ask_thread_index
      elif aid == "cancel_inflight":
        if self.cancel_inflight_ask():
          self.flash_message = "Canceled active Q&A turn"
        else:
          self.flash_message = "No active Q&A stream to cancel"
      elif aid == "clear_all":
        self.clear_all_qa()
        self._close_ask_to_normal(restore_scroll=True)
        self.flash_message = "Cleared all Q&A threads"
      elif aid == "new_thread":
        self._open_ask_input(
            target_thread_id=None,
            anchor_line=self.current_source_line(),
            return_mode=InputMode.ASK_DRAWER,
        )
      elif aid == "ask_followup":
        if thread is not None:
          self._open_ask_input(
              target_thread_id=thread.thread_id,
              anchor_line=thread.anchor_line,
              return_mode=InputMode.ASK_DRAWER,
          )
        else:
          self._open_ask_input(
              target_thread_id=None,
              anchor_line=self.current_source_line(),
              return_mode=InputMode.ASK_DRAWER,
          )
      elif aid == "promote_to_comment" and self.qa_store.threads:
        p_idx = (
            self.ask_index_cursor
            if self.ask_index_view
            else self.ask_thread_index
        )
        p_idx = max(0, min(len(self.qa_store.threads) - 1, p_idx))
        target_thr = self.qa_store.threads[p_idx]
        self._close_ask_to_normal(restore_scroll=False)
        self._jump_to_source_line(target_thr.anchor_line)
        self.comment_target_line = target_thr.anchor_line
        existing = self.state.comments.get(target_thr.anchor_line, "")
        self.input_buffer = existing
        self.input_cursor = len(existing)
        self.mode = InputMode.COMMENT
        self._clamp_positions()
      elif aid == "jump_to_anchor" and self.qa_store.threads:
        if self.ask_index_view:
          self.ask_thread_index = max(
              0, min(len(self.qa_store.threads) - 1, self.ask_index_cursor)
          )
          self.ask_scroll_top = 0
          self.ask_index_view = False
        elif thread is not None:
          self._close_ask_to_normal(restore_scroll=False)
          self._jump_to_source_line(thread.anchor_line)
      elif aid == "prev_thread" and self.qa_store.threads:
        self.ask_thread_index = (self.ask_thread_index - 1) % len(
            self.qa_store.threads
        )
        self.ask_index_cursor = self.ask_thread_index
        self.ask_scroll_top = 0
      elif aid == "next_thread" and self.qa_store.threads:
        self.ask_thread_index = (self.ask_thread_index + 1) % len(
            self.qa_store.threads
        )
        self.ask_index_cursor = self.ask_thread_index
        self.ask_scroll_top = 0
      elif aid == "delete_entry" and self.qa_store.threads:
        target_idx = (
            self.ask_index_cursor
            if self.ask_index_view
            else self.ask_thread_index
        )
        target_idx = max(0, min(len(self.qa_store.threads) - 1, target_idx))
        target_thr = self.qa_store.threads[target_idx]
        # Prefer deleting a queued turn without disturbing an active stream.
        queued_turns = [
            t
            for t in target_thr.turns
            if t.status == mdview_qa_store.QaTurnStatus.QUEUED
        ]
        if queued_turns and not self.ask_index_view and len(target_thr.turns) > 1:
          rm_turn = queued_turns[-1]
          target_thr.turns.remove(rm_turn)
          self._ask_queue = [
              pair
              for pair in self._ask_queue
              if pair != (target_thr.thread_id, rm_turn.turn_id)
          ]
          self._persist_qa()
        else:
          # Prune queue and delete thread BEFORE advancing queue so canceled
          # active slot never dequeues a deleted thread's queued turn!
          owned_active = (
              self._active_ask_target is not None
              and self._active_ask_target[0] == target_thr.thread_id
          )
          self._ask_queue = [
              pair
              for pair in self._ask_queue
              if pair[0] != target_thr.thread_id
          ]
          if owned_active:
            self.cancel_inflight_ask(advance_queue=False)
          self.qa_store.threads.pop(target_idx)
          self.ask_thread_index = max(
              0, min(len(self.qa_store.threads) - 1, self.ask_thread_index)
          )
          self.ask_index_cursor = self.ask_thread_index
          self.ask_scroll_top = 0
          self._persist_qa()
          if owned_active:
            self._dequeue_next_turn()
          if not self.qa_store.threads:
            self._close_ask_to_normal(restore_scroll=True)
      elif self.ask_index_view and self.qa_store.threads:
        if aid in ("scroll_down", "half_down", "page_down"):
          self.ask_index_cursor = min(
              len(self.qa_store.threads) - 1, self.ask_index_cursor + 1
          )
        elif aid in ("scroll_up", "half_up", "page_up"):
          self.ask_index_cursor = max(0, self.ask_index_cursor - 1)
      elif thread is not None:
        lines, turn_starts = self._build_ask_thread_render_lines(
            thread, self.term_cols
        )
        max_top = max(0, len(lines) - body_rows)
        half_b = max(1, body_rows // 2)
        if aid == "scroll_down":
          self.ask_scroll_top = min(max_top, self.ask_scroll_top + 1)
        elif aid == "scroll_up":
          self.ask_scroll_top = max(0, self.ask_scroll_top - 1)
        elif aid == "half_down":
          self.ask_scroll_top = min(max_top, self.ask_scroll_top + half_b)
        elif aid == "half_up":
          self.ask_scroll_top = max(0, self.ask_scroll_top - half_b)
        elif aid == "page_down":
          self.ask_scroll_top = min(max_top, self.ask_scroll_top + body_rows)
        elif aid == "page_up":
          self.ask_scroll_top = max(0, self.ask_scroll_top - body_rows)
        elif aid == "next_turn":
          for start in turn_starts:
            if start > self.ask_scroll_top:
              self.ask_scroll_top = min(max_top, start)
              break
        elif aid == "prev_turn":
          for start in reversed(turn_starts):
            if start < self.ask_scroll_top:
              self.ask_scroll_top = start
              break
      return None

    # --- NORMAL mode dispatch ---
    self.flash_message = ""
    vis = self.viewport_height()
    half = max(1, vis // 2)
    act = self.dispatcher.resolve_action("normal", chord)
    if act is None:
      return None
    aid = act.action_id

    if aid == "move_down":
      self.state.cursor_row += 1
      self._clamp_positions()
    elif aid == "move_up":
      self.state.cursor_row -= 1
      self._clamp_positions()
    elif aid == "page_down":
      self.state.cursor_row += vis
      self.state.scroll_top += vis
      self._clamp_positions()
    elif aid == "page_up":
      self.state.cursor_row -= vis
      self.state.scroll_top -= vis
      self._clamp_positions()
    elif aid == "half_down":
      self.state.cursor_row += half
      self.state.scroll_top += half
      self._clamp_positions()
    elif aid == "half_up":
      self.state.cursor_row -= half
      self.state.scroll_top -= half
      self._clamp_positions()
    elif aid == "top":
      self.state.cursor_row = 0
      self._clamp_positions()
    elif aid == "bottom":
      self.state.cursor_row = max(0, len(self.active_lines()) - 1)
      self._clamp_positions()
    elif aid == "comment":
      line_no = self.current_source_line()
      self.comment_target_line = line_no
      existing = self.state.comments.get(line_no, "")
      self.input_buffer = existing
      self.input_cursor = len(existing)
      self.mode = InputMode.COMMENT
    elif aid == "external_editor":
      line_no = self.current_source_line()
      existing = self.state.comments.get(line_no, "")
      self._open_external_comment_editor(existing, line_no)
    elif aid == "delete_comment":
      line_no = self.current_source_line()
      if line_no in self.state.comments:
        self.state.comments.pop(line_no, None)
        self._persist()
        self.flash_message = f"Deleted comment on L{line_no}"
      else:
        self.flash_message = f"No comment on L{line_no}"
    elif aid == "clear_comments":
      count = len(self.state.comments)
      self.state.comments.clear()
      mdview_review_store.clear_review_state(
          self.filepath, reviews_dir=self.reviews_dir
      )
      self.flash_message = f"Cleared all {count} draft comment(s)"
    elif aid == "comments_drawer":
      if self.state.comments:
        self.drawer_index = 0
        self.mode = InputMode.DRAWER
      else:
        self.flash_message = "No comments yet (press c to comment on a line)"
    elif aid == "next_comment":
      self._jump_comment(forward=True)
    elif aid == "prev_comment":
      self._jump_comment(forward=False)
    elif aid == "ask":
      line_no = self.current_source_line()
      existing_thr = self.qa_store.find_thread_for_line(line_no)
      self._open_ask_input(
          target_thread_id=(
              existing_thr.thread_id if existing_thr is not None else None
          ),
          anchor_line=line_no,
          return_mode=InputMode.NORMAL,
      )
    elif aid == "toggle_ask_drawer":
      if self.qa_store.threads:
        self._snapshot_scroll_before_ask()
        self.unread_ask_answers = 0
        self.ask_index_view = False
        self.mode = InputMode.ASK_DRAWER
        self._clamp_positions()
      else:
        ask_key = self.config.keymap.format_keys("normal", "ask", max_keys=1)
        self.flash_message = f"No Q&A threads yet (press {ask_key} to ask)"
    elif aid == "search":
      self.input_buffer = ""
      self.input_cursor = 0
      self.mode = InputMode.SEARCH
    elif aid == "search_next":
      self._run_search(forward=True)
    elif aid == "search_prev":
      self._run_search(forward=False)
    elif aid == "toggle_raw":
      target_src = self.current_source_line()
      self.raw_mode = not self.raw_mode
      self._jump_to_source_line(target_src)
      if not self.raw_mode:
        self.needs_image_reupload = True
      self.flash_message = "Raw Markdown view" if self.raw_mode else "Rendered view"
    elif aid == "reload" and self.reload_fn is not None:
      self._reload_document()
      self.flash_message = "Reloaded from disk"
    elif aid == "zoom_in":
      new_zoom = min(
          mdview_constants.MAX_DIAGRAM_ZOOM,
          round(self.diagram_zoom + mdview_constants.DIAGRAM_ZOOM_STEP, 2),
      )
      self.diagram_zoom = new_zoom
      self._reload_document()
      self.flash_message = f"Diagram zoom: {round(self.diagram_zoom * 100)}%"
    elif aid == "zoom_out":
      new_zoom = max(
          mdview_constants.MIN_DIAGRAM_ZOOM,
          round(self.diagram_zoom - mdview_constants.DIAGRAM_ZOOM_STEP, 2),
      )
      self.diagram_zoom = new_zoom
      self._reload_document()
      self.flash_message = f"Diagram zoom: {round(self.diagram_zoom * 100)}%"
    elif aid == "zoom_reset":
      self.diagram_zoom = 1.0
      self._reload_document()
      self.flash_message = "Diagram zoom: 100%"
    elif aid == "help":
      self.mode = InputMode.HELP
    elif aid == "open_picker":
      self.shutdown_ask()
      self._persist()
      return ExitOutcome(
          decision=mdview_review_store.ReviewStatus.COMMENT_ONLY,
          feedback_text="",
          copy_to_clipboard=False,
          switch_to_picker=True,
      )
    elif aid == "quit_export":
      self.shutdown_ask()
      self._persist()
      feedback = mdview_review_store.format_jetski_feedback(
          self.state.filename,
          self.state.comments,
          decision=mdview_review_store.ReviewStatus.COMMENT_ONLY,
      )
      return ExitOutcome(
          decision=mdview_review_store.ReviewStatus.COMMENT_ONLY,
          feedback_text=feedback,
          copy_to_clipboard=bool(feedback),
      )
    elif aid == "approve":
      self.shutdown_ask()
      feedback = mdview_review_store.format_jetski_feedback(
          self.state.filename,
          self.state.comments,
          decision=mdview_review_store.ReviewStatus.APPROVED,
      )
      mdview_review_store.clear_review_state(
          self.filepath, reviews_dir=self.reviews_dir
      )
      self.state.comments.clear()
      return ExitOutcome(
          decision=mdview_review_store.ReviewStatus.APPROVED,
          feedback_text=feedback,
          copy_to_clipboard=True,
      )
    elif aid == "quit_no_export":
      self.shutdown_ask()
      self._persist()
      return ExitOutcome(
          decision=mdview_review_store.ReviewStatus.COMMENT_ONLY,
          feedback_text="",
          copy_to_clipboard=False,
      )

    return None

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0005
  def _format_gutter(self, row_idx: int, src_line: int, is_caret: bool) -> str:
    """Renders the 7-column gutter (`●▸ 34┃ `, `?▸ 82┃ `, or `2▸ 45┃ `)."""
    sgr = mdview_constants.DRACULA_SGR
    row_cmts = self._comments_for_row(row_idx, src_line)
    count = len(row_cmts)
    if count == 1:
      badge = f"{sgr['cyan']}●"
    elif count >= 2:
      count_char = str(count) if count < 10 else "+"
      badge = f"{sgr['yellow']}{count_char}"
    elif self._has_qa_for_row(row_idx, src_line):
      badge = f"{sgr['purple']}?"
    else:
      badge = " "
    if is_caret:
      return f"{badge}{sgr['bold_purple']}▸{src_line:>3d}┃{sgr['reset']} "
    return f"{badge}{sgr['comment']} {src_line:>3d}│{sgr['reset']} "

  def consume_pending_image_uploads(self) -> tuple[str, ...]:
    """Returns pending Kitty upload escapes once so they run outside `?2026h`."""
    if self.needs_image_reupload and not self.raw_mode:
      self.needs_image_reupload = False
      return self.document.upload_escapes
    return ()

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  def _build_dynamic_help_sections(
      self,
  ) -> tuple[tuple[str, tuple[tuple[str, str], ...]], ...]:
    """Builds help overlay rows dynamically from the active resolved `Keymap`."""
    km = self.config.keymap
    fk = km.format_keys
    return (
        (
            "Navigation",
            (
                (f"{fk('normal', 'move_down')} / {fk('normal', 'move_up')}", "Move caret down / up"),
                (f"{fk('normal', 'half_down')} / {fk('normal', 'half_up')}", "Scroll half-page down / up"),
                (f"{fk('normal', 'page_down')} / {fk('normal', 'page_up')}", "Scroll full page down / up"),
                (f"{fk('normal', 'top')} / {fk('normal', 'bottom')}", "Jump to top / bottom"),
                (
                    f"{fk('normal', 'search')} , {fk('normal', 'search_next')}/{fk('normal', 'search_prev')}",
                    "Search text, next / previous match",
                ),
            ),
        ),
        (
            "Commenting & Review",
            (
                (fk("normal", "comment"), "Add or edit inline comment at caret line"),
                (fk("normal", "external_editor"), "Edit comment in emacs-client.sh"),
                (fk("normal", "delete_comment"), "Delete comment on current line"),
                (fk("normal", "clear_comments"), "Clear ALL saved draft comments"),
                (
                    f"{fk('normal', 'next_comment')} / {fk('normal', 'prev_comment')}",
                    "Jump to next / previous comment",
                ),
                (fk("normal", "comments_drawer"), "Open Comments Drawer"),
            ),
        ),
        (
            "Ask Q&A Drawer",
            (
                (fk("normal", "ask"), "Ask question at caret line (!prefix = deep)"),
                (fk("normal", "toggle_ask_drawer"), "Open Q&A drawer in browse mode"),
                (
                    f"{fk('ask_drawer', 'prev_thread')}/{fk('ask_drawer', 'next_thread')} , "
                    f"{fk('ask_drawer', 'toggle_thread_index')}",
                    "Switch Q&A thread / toggle Thread Index",
                ),
                (
                    f"{fk('ask_drawer', 'promote_to_comment')} , "
                    f"{fk('ask_drawer', 'toggle_height')} , "
                    f"{fk('ask_drawer', 'cancel_inflight')}",
                    "Promote to comment / resize / cancel stream",
                ),
            ),
        ),
        (
            "View & Finish",
            (
                (
                    f"{fk('normal', 'zoom_in')} / {fk('normal', 'zoom_out')} / {fk('normal', 'zoom_reset')}",
                    "Zoom diagrams +25% / -25% / 100%",
                ),
                (
                    f"{fk('normal', 'toggle_raw')} / {fk('normal', 'reload')} / {fk('normal', 'open_picker')}",
                    "Raw view / reload / fzf picker",
                ),
                (fk("normal", "quit_export"), "Copy [file.md] comments & exit (keeps draft)"),
                (fk("normal", "approve"), "Copy [Approved] & exit (clears draft)"),
                (fk("normal", "quit_no_export"), "Quit without copying (keeps draft)"),
            ),
        ),
    )

  def _render_help_frame(self) -> str:
    """Renders the centered Keyboard Shortcuts help overlay from active bindings."""
    sgr = mdview_constants.DRACULA_SGR
    box_w = min(max(50, self.term_cols - 4), 96)
    inner_w = box_w - 4
    key_col = min(30, max(16, inner_w // 3))
    desc_col = max(10, inner_w - key_col - 2)
    left_pad = " " * max(0, (self.term_cols - box_w) // 2)

    sections = self._build_dynamic_help_sections()
    body_rows: list[str] = []
    title = " mdview Keyboard Shortcuts "
    top_rule = "─" * max(0, box_w - 2 - len(title))
    body_rows.append(
        f"{left_pad}{sgr['purple']}╭─{sgr['bold_purple']}{title}"
        f"{sgr['purple']}{top_rule[:-1] if len(top_rule) > 0 else ''}╮{sgr['reset']}"
    )
    for sec_idx, (sec_name, bindings) in enumerate(sections):
      if sec_idx > 0:
        body_rows.append(
            f"{left_pad}{sgr['purple']}│{' ' * (box_w - 2)}│{sgr['reset']}"
        )
      sec_pad = " " * max(0, inner_w - len(sec_name))
      body_rows.append(
          f"{left_pad}{sgr['purple']}│ {sgr['yellow']}{sec_name}{sec_pad}"
          f"{sgr['purple']} │{sgr['reset']}"
      )
      for keys_label, desc in bindings:
        k_txt = keys_label[:key_col].ljust(key_col)
        d_txt = desc[:desc_col].ljust(desc_col)
        body_rows.append(
            f"{left_pad}{sgr['purple']}│ {sgr['cyan']}{k_txt}  "
            f"{sgr['fg']}{d_txt}{sgr['purple']} │{sgr['reset']}"
        )
    body_rows.append(
        f"{left_pad}{sgr['purple']}╰{'─' * (box_w - 2)}╯{sgr['reset']}"
    )

    out: list[str] = ["\x1b[?2026h\x1b[H"]
    avail_rows = max(3, self.term_rows - 1)
    if len(body_rows) > avail_rows and avail_rows >= 3:
      visible_body = body_rows[: avail_rows - 1] + [body_rows[-1]]
    else:
      visible_body = body_rows
    top_margin = max(0, (avail_rows - len(visible_body)) // 2)
    for r_idx in range(avail_rows):
      out.append("\x1b[2K")
      content_idx = r_idx - top_margin
      if 0 <= content_idx < len(visible_body):
        out.append(visible_body[content_idx])
      out.append("\r\n")

    close_keys = self.config.keymap.format_keys("help", "close", sep=", ")
    footer = f" Help — press {close_keys} to return to document "
    pad_len = max(0, self.term_cols - len(footer))
    out.append(
        f"\x1b[2K{sgr['bar_bg']}{sgr['bold_purple']}{footer[:self.term_cols]}"
        f"{' ' * pad_len}{sgr['reset']}\x1b[?25l\x1b[?2026l"
    )
    return "".join(out)

  def _render_ask_drawer_rows(self) -> list[str]:
    """Renders header and scrollable body rows for the docked Q&A drawer."""
    sgr = mdview_constants.DRACULA_SGR
    drawer_rows = self._ask_drawer_height()
    body_rows = max(1, drawer_rows - 1)
    out: list[str] = []
    threads = self.qa_store.threads
    q_badge = f" +{len(self._ask_queue)}q" if self._ask_queue else ""

    if self.ask_index_view:
      header = (
          f" Ask Thread Index ({len(threads)} threads{q_badge}) — "
          "j/k:select Enter:open x:del L:thread Esc:close"
      )
      out.append(
          f"\x1b[2K{sgr['bold_purple']}{header[:self.term_cols]}{sgr['reset']}\r\n"
      )
      start_idx = max(0, self.ask_index_cursor - body_rows + 1)
      for row_i in range(body_rows):
        out.append("\x1b[2K")
        t_idx = start_idx + row_i
        if t_idx < len(threads):
          thr = threads[t_idx]
          marker = f"{sgr['cyan']}▸ " if t_idx == self.ask_index_cursor else "  "
          status_txt = thr.latest_status.value
          q_preview = thr.opening_question.replace("\n", " ")
          prefix = f"L{thr.anchor_line:<4d} [{status_txt:<9s}] ({len(thr.turns)}t) "
          snippet = q_preview[: max(8, self.term_cols - len(prefix) - 4)]
          out.append(
              f"{marker}{sgr['yellow']}{prefix}{sgr['fg']}{snippet}{sgr['reset']}"
          )
        out.append("\r\n")
      return out

    thread = self._active_qa_thread()
    if thread is None:
      header = " Ask Q&A — type a question below (prefix ! for deep mode)"
      out.append(
          f"\x1b[2K{sgr['bold_purple']}{header[:self.term_cols]}{sgr['reset']}\r\n"
      )
      for _ in range(body_rows):
        out.append("\x1b[2K\r\n")
      return out

    thr_pos = self.ask_thread_index + 1
    status_lbl = thread.latest_status.value
    progress_msg = next(
        (t.status_message for t in reversed(thread.turns) if t.status_message),
        "",
    )
    progress_part = f" · {progress_msg}" if progress_msg else ""
    header = (
        f" Ask [{thr_pos}/{len(threads)}] L{thread.anchor_line} · "
        f"{len(thread.turns)}t · {status_lbl}{progress_part}{q_badge} — "
        "[/]:thr {/}:turn L:list a:ask N:new c:cmt z:size C-c:stop Esc:close"
    )
    out.append(
        f"\x1b[2K{sgr['bold_purple']}{header[:self.term_cols]}{sgr['reset']}\r\n"
    )
    rendered_lines, _ = self._build_ask_thread_render_lines(
        thread, self.term_cols
    )
    max_top = max(0, len(rendered_lines) - body_rows)
    self.ask_scroll_top = max(0, min(max_top, self.ask_scroll_top))
    for row_i in range(body_rows):
      out.append("\x1b[2K")
      line_idx = self.ask_scroll_top + row_i
      if line_idx < len(rendered_lines):
        out.append(rendered_lines[line_idx])
      out.append("\r\n")
    return out

  def _ask_status_badge(self) -> str:
    """Returns compact background Q&A indicator for the bottom status bar."""
    if self.mode in (InputMode.ASK_DRAWER, InputMode.ASK_INPUT):
      return ""
    if self.ask_in_flight:
      queued = len(self._ask_queue)
      return f" · ASK… +{queued}" if queued > 0 else " · ASK…"
    if self.unread_ask_answers > 0:
      return f" · ASK:{self.unread_ask_answers} new"
    if self.qa_store.threads:
      return f" · {len(self.qa_store.threads)} qa"
    return ""

  def render_frame(self) -> str:
    """Renders a complete synchronized-update ANSI terminal screen frame."""
    sgr = mdview_constants.DRACULA_SGR
    if self.mode == InputMode.HELP:
      return self._render_help_frame()

    lines = self.active_lines()
    vis = self.viewport_height()
    out: list[str] = ["\x1b[?2026h\x1b[H"]

    if self.needs_image_reupload and not self.raw_mode:
      out.extend(self.document.upload_escapes)
      self.needs_image_reupload = False

    prev_src = -1
    for screen_r in range(vis):
      doc_idx = self.state.scroll_top + screen_r
      out.append("\x1b[2K")
      if doc_idx >= len(lines):
        out.append(f"{sgr['comment']}    ~ │{sgr['reset']}\r\n")
        continue

      if self.raw_mode:
        src_line = doc_idx + 1
      elif doc_idx < len(self.document.source_lines):
        src_line = self.document.source_lines[doc_idx]
      else:
        src_line = 1

      is_caret = doc_idx == self.state.cursor_row
      if src_line == prev_src and not is_caret and not self.raw_mode:
        gutter = f" {sgr['comment']}   ·│{sgr['reset']} "
      else:
        gutter = self._format_gutter(doc_idx, src_line, is_caret)
      prev_src = src_line

      out.append(gutter)
      out.append(lines[doc_idx])
      out.append("\r\n")

    # Separator bar
    horiz = "─" * max(0, self.term_cols - 6)
    out.append(f"\x1b[2K{sgr['comment']}─────┴{horiz}{sgr['reset']}\r\n")

    cur_src = self.current_source_line()
    total_src = max(1, len(self.document.raw_lines))
    num_cmts = len(self.state.comments)

    cur_row_cmts = self._comments_for_row(self.state.cursor_row, cur_src)
    cur_span = self._collapse_span_for_row(self.state.cursor_row)

    ask_prompt_prefix = ""
    if self.mode in (InputMode.ASK_DRAWER, InputMode.ASK_INPUT):
      out.extend(self._render_ask_drawer_rows())
      if self.mode == InputMode.ASK_INPUT:
        target_label = f"L{self.ask_input_anchor_line}"
        ask_prompt_prefix = (
            f" Ask ({target_label}) [Enter:send !:deep C-g:emacs Esc:cancel]: "
        )
        avail = max(8, self.term_cols - len(ask_prompt_prefix) - 1)
        start = max(0, self.input_cursor - avail + 2)
        visible_in = self.input_buffer[start : start + avail]
        out.append(
            f"\x1b[2K{sgr['prompt_bg']}{sgr['cyan']}{ask_prompt_prefix}"
            f"{sgr['fg']}{visible_in}{sgr['reset']}\r\n"
        )
    elif self.mode == InputMode.DRAWER:
      sorted_cmts = sorted(self.state.comments.items())
      drawer_rows = min(8, max(3, len(sorted_cmts) + 1))
      out.append(
          f"\x1b[2K{sgr['bold_purple']} Comments ({num_cmts}) — "
          f"j/k:select  Enter:jump  e:edit  E:emacs  r:raw  x:del  Esc:close"
          f"{sgr['reset']}\r\n"
      )
      for d_idx in range(drawer_rows - 1):
        out.append("\x1b[2K")
        if d_idx < len(sorted_cmts):
          c_line, c_text = sorted_cmts[d_idx]
          flat = c_text.replace("\n", " ↵ ")
          marker = f"{sgr['cyan']}▸ " if d_idx == self.drawer_index else "  "
          snippet = flat[: max(10, self.term_cols - 14)]
          out.append(
              f"{marker}{sgr['yellow']}L{c_line:<4d}{sgr['fg']} {snippet}{sgr['reset']}"
          )
        out.append("\r\n")
    elif self.mode == InputMode.COMMENT:
      prefix = f" Comment (L{self.comment_target_line}) [Enter:save C-g:emacs Esc:cancel]: "
      avail = max(8, self.term_cols - len(prefix) - 1)
      start = max(0, self.input_cursor - avail + 2)
      visible_in = self.input_buffer[start : start + avail]
      out.append(
          f"\x1b[2K{sgr['prompt_bg']}{sgr['cyan']}{prefix}"
          f"{sgr['fg']}{visible_in}{sgr['reset']}\r\n"
      )
    elif self.mode == InputMode.SEARCH:
      prefix = " Search /: "
      visible_in = self.input_buffer[: max(8, self.term_cols - len(prefix) - 1)]
      out.append(
          f"\x1b[2K{sgr['prompt_bg']}{sgr['yellow']}{prefix}"
          f"{sgr['fg']}{visible_in}{sgr['reset']}\r\n"
      )
    elif len(cur_row_cmts) == 1:
      c_line, c_text = cur_row_cmts[0]
      flat = c_text.replace("\n", " ↵ ")
      action_hint = " [c:edit E/C-g:emacs x:del]"
      prefix = f" 💬 L{c_line}: "
      limit = max(12, self.term_cols - len(prefix) - len(action_hint) - 2)
      clipped = flat[:limit] + ("…" if len(flat) > limit else "")
      out.append(
          f"\x1b[2K{sgr['cyan']}{prefix}"
          f"{sgr['yellow']}{clipped}{sgr['comment']}{action_hint}"
          f"{sgr['reset']}\r\n"
      )
    elif len(cur_row_cmts) > 1:
      span_hi = (
          cur_span.end_source_line
          if cur_span and cur_span.end_source_line >= cur_span.source_line
          else cur_row_cmts[-1][0]
      )
      span_lo = cur_span.source_line if cur_span else cur_row_cmts[0][0]
      joined = " | ".join(
          f"L{ln}: {txt.replace(chr(10), ' ↵ ')}" for ln, txt in cur_row_cmts
      )
      header = f" 💬 L{span_lo}–{span_hi} ({len(cur_row_cmts)} cmts, C:edit): "
      limit = max(12, self.term_cols - len(header) - 2)
      clipped = joined[:limit] + ("…" if len(joined) > limit else "")
      out.append(
          f"\x1b[2K{sgr['cyan']}{header}"
          f"{sgr['yellow']}{clipped}{sgr['reset']}\r\n"
      )
    elif self.flash_message:
      out.append(
          f"\x1b[2K{sgr['orange']} {self.flash_message[:self.term_cols - 2]}"
          f"{sgr['reset']}\r\n"
      )

    # Bottom status bar (no trailing \r\n so last row never scrolls screen!)
    cmt_label = f"{num_cmts} cmt" if num_cmts == 1 else f"{num_cmts} cmts"
    ask_badge = self._ask_status_badge()
    left_stat = (
        f" {self.state.filename} · L{cur_src}/{total_src} ({cmt_label})"
        f"{ask_badge} "
    )
    km = self.config.keymap
    hints = (
        f"{km.format_keys('normal', 'move_down', max_keys=1)}/"
        f"{km.format_keys('normal', 'move_up', max_keys=1)}:move "
        f"{km.format_keys('normal', 'comment', max_keys=1)}:cmt "
        f"{km.format_keys('normal', 'ask', max_keys=1)}:ask "
        f"{km.format_keys('normal', 'external_editor')}:emacs "
        f"{km.format_keys('normal', 'delete_comment', max_keys=1)}:del "
        f"{km.format_keys('normal', 'comments_drawer', max_keys=1)}:list "
        f"{km.format_keys('normal', 'help', max_keys=1)}:help "
        f"{km.format_keys('normal', 'approve', max_keys=1)}:approve "
        f"{km.format_keys('normal', 'quit_export', max_keys=1)}:done"
    )
    max_hints = max(0, self.term_cols - len(left_stat) - 1)
    status_line = (
        f"{sgr['bar_bg']}{sgr['bold_purple']}{left_stat}"
        f"{sgr['comment']}{hints[:max_hints]}"
    )
    pad_len = max(0, self.term_cols - len(left_stat) - len(hints[:max_hints]))
    out.append(f"\x1b[2K{status_line}{' ' * pad_len}{sgr['reset']}")

    if self.mode in (InputMode.COMMENT, InputMode.SEARCH, InputMode.ASK_INPUT):
      if self.mode == InputMode.COMMENT:
        prefix_len = len(
            f" Comment (L{self.comment_target_line}) [Enter:save C-g:emacs Esc:cancel]: "
        )
      elif self.mode == InputMode.ASK_INPUT:
        prefix_len = len(ask_prompt_prefix)
      else:
        prefix_len = len(" Search /: ")
      avail = max(8, self.term_cols - prefix_len - 1)
      start = max(0, self.input_cursor - avail + 2)
      col_one_based = min(
          self.term_cols, prefix_len + (self.input_cursor - start) + 1
      )
      prompt_row_one_based = self.term_rows - 1
      out.append(f"\x1b[{prompt_row_one_based};{col_one_based}H\x1b[?25h")
    else:
      out.append("\x1b[?25l")

    out.append("\x1b[?2026l")
    return "".join(out)


def read_key_token(
    tty_fd: int,
) -> tui_keybindings.KeyChord | tui_keybindings.MouseEvent:
  """Reads and decodes one key chord or mouse event via `TerminalKeyDecoder`."""
  return tui_keybindings.TerminalKeyDecoder.decode_fd(tty_fd)


def run_interactive_tui(
    filepath: str,
    diagram_mode: mdview_constants.DiagramMode = mdview_constants.DiagramMode.AUTO,
    tmux_passthrough: bool = False,
    cache_dir: str | None = None,
    config: mdview_config.MdviewConfig | None = None,
    session_dir: str | None = None,
) -> ExitOutcome:
  """Runs the interactive alternate-screen Markdown viewer, commenter, and Q&A drawer."""
  tty_fd = os.open("/dev/tty", os.O_RDWR)
  orig_termios = termios.tcgetattr(tty_fd)
  resize_pending = False

  def _on_sigwinch(signum: int, frame: object) -> None:
    del signum, frame
    nonlocal resize_pending
    resize_pending = True

  def _load_and_render(
      prose_cols: int, diagram_cols: int, diagram_zoom: float
  ) -> mdview.RenderedDocument:
    with open(filepath, encoding="utf-8") as f:
      raw_md = f.read()
    return mdview.render_document(
        markdown_text=raw_md,
        columns=prose_cols,
        diagram_mode=diagram_mode,
        tmux_passthrough=tmux_passthrough,
        cache_dir=cache_dir,
        diagram_columns=diagram_cols,
        diagram_zoom=diagram_zoom,
    )

  def _enter_raw() -> None:
    tty.setraw(tty_fd)
    write_all_fd(tty_fd, b"\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h")

  def _leave_raw() -> None:
    write_all_fd(tty_fd, b"\x1b[?1006l\x1b[?1000l\x1b[?25h\x1b[?1049l")
    termios.tcsetattr(tty_fd, termios.TCSADRAIN, orig_termios)

  def _suspended_editor(initial_text: str, line_no: int) -> str | None:
    _leave_raw()
    try:
      return _default_external_editor(initial_text, line_no)
    finally:
      _enter_raw()

  prev_handler = signal.signal(signal.SIGWINCH, _on_sigwinch)
  wakeup_r, wakeup_w = os.pipe()
  os.set_blocking(wakeup_r, False)
  os.set_blocking(wakeup_w, False)
  prev_wakeup_fd = signal.set_wakeup_fd(wakeup_w, warn_on_full_buffer=False)
  ctrl: ViewerController | None = None
  try:
    geom = mdview_kitty.query_terminal_geometry()
    avail_cols = max(
        mdview_constants.MIN_COLUMNS, geom.cols - mdview_constants.GUTTER_WIDTH
    )
    prose_cols = min(mdview_constants.DEFAULT_MAX_COLUMNS, avail_cols)
    diagram_cols = max(mdview_constants.MIN_COLUMNS, avail_cols - 2)
    initial_doc = _load_and_render(prose_cols, diagram_cols, 1.0)
    ctrl = ViewerController(
        filepath=filepath,
        document=initial_doc,
        term_cols=geom.cols,
        term_rows=geom.rows,
        external_editor_fn=_suspended_editor,
        reload_fn=_load_and_render,
        config=config,
        session_dir=session_dir,
    )
    _enter_raw()
    try:
      while True:
        if resize_pending:
          resize_pending = False
          new_geom = mdview_kitty.query_terminal_geometry()
          ctrl.resize(new_geom.cols, new_geom.rows)
        for upload_seq in ctrl.consume_pending_image_uploads():
          write_all_fd(tty_fd, upload_seq.encode("utf-8"))
        frame_bytes = ctrl.render_frame().encode("utf-8")
        write_all_fd(tty_fd, frame_bytes)

        watch_fds = [tty_fd, wakeup_r, *ctrl.ask_poll_fds()]
        try:
          readable, _, _ = select.select(watch_fds, [], [])
        except InterruptedError:
          continue

        if wakeup_r in readable:
          try:
            os.read(wakeup_r, 1024)
          except BlockingIOError:
            pass

        ask_fds = set(ctrl.ask_poll_fds())
        if ask_fds.intersection(readable):
          ctrl.poll_ask_events()

        if tty_fd not in readable:
          continue

        try:
          token = read_key_token(tty_fd)
        except InterruptedError:
          continue
        outcome = ctrl.handle_key(token)
        if outcome is not None:
          return outcome
    finally:
      if ctrl is not None:
        ctrl.shutdown_ask()
      _leave_raw()
  finally:
    signal.set_wakeup_fd(prev_wakeup_fd)
    signal.signal(signal.SIGWINCH, prev_handler)
    os.close(wakeup_r)
    os.close(wakeup_w)
    os.close(tty_fd)
