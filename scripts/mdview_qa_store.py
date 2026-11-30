"""Separate per-document Q&A thread persistence and excerpt extraction.

Stores exploratory Q&A threads under `~/.local/share/mdview/qa/<sha256>.json`,
strictly isolated from draft review comments in `~/.local/share/mdview/reviews/`.

Usage Example:
  store = load_qa_store("/path/to/plan.md")
  thread = store.get_or_create_thread(anchor_line=82)
  save_qa_store(store)
"""

from __future__ import annotations

from collections.abc import Sequence
import dataclasses
import enum
import hashlib
import json
import os
import tempfile
import time
import uuid

import mdview_constants


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
class QaTurnStatus(enum.StrEnum):
  """Lifecycle status of a single Q&A turn inside a thread."""

  QUEUED = "QUEUED"
  STREAMING = "STREAMING"
  DONE = "DONE"
  CANCELED = "CANCELED"
  ERROR = "ERROR"


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
@dataclasses.dataclass
class QaTurn:
  """One question-and-answer turn within a `QaThread`."""

  turn_id: str
  question: str
  mode: str  # "fast" or "deep"
  status: QaTurnStatus = QaTurnStatus.QUEUED
  answer: str = ""
  status_message: str = ""
  error_message: str = ""
  metadata: dict[str, object] = dataclasses.field(default_factory=dict)
  created_at: float = dataclasses.field(default_factory=time.time)
  completed_at: float | None = None

  def to_dict(self) -> dict[str, object]:
    """Serializes this turn into a JSON-compatible dictionary."""
    return {
        "turn_id": self.turn_id,
        "question": self.question,
        "mode": self.mode,
        "status": self.status.value,
        "answer": self.answer,
        "status_message": self.status_message,
        "error_message": self.error_message,
        "metadata": self.metadata,
        "created_at": self.created_at,
        "completed_at": self.completed_at,
    }

  @classmethod
  def from_dict(cls, raw: dict[str, object]) -> QaTurn:
    """Deserializes a `QaTurn`, normalizing interrupted turns to `CANCELED`."""
    raw_status = str(raw.get("status", QaTurnStatus.DONE.value))
    try:
      status = QaTurnStatus(raw_status)
    except ValueError:
      status = QaTurnStatus.CANCELED
    if status in (QaTurnStatus.QUEUED, QaTurnStatus.STREAMING):
      status = QaTurnStatus.CANCELED
    raw_meta = raw.get("metadata")
    metadata: dict[str, object] = (
        dict(raw_meta) if isinstance(raw_meta, dict) else {}
    )
    created = raw.get("created_at")
    completed = raw.get("completed_at")
    return cls(
        turn_id=str(raw.get("turn_id", uuid.uuid4().hex[:12])),
        question=str(raw.get("question", "")),
        mode=str(raw.get("mode", "fast")),
        status=status,
        answer=str(raw.get("answer", "")),
        status_message=str(raw.get("status_message", "")),
        error_message=str(raw.get("error_message", "")),
        metadata=metadata,
        created_at=float(created) if isinstance(created, (int, float)) else 0.0,
        completed_at=(
            float(completed) if isinstance(completed, (int, float)) else None
        ),
    )


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
@dataclasses.dataclass
class QaThread:
  """Per-line Q&A conversation thread anchored to a 1-based raw source line."""

  thread_id: str
  anchor_line: int
  turns: list[QaTurn] = dataclasses.field(default_factory=list)
  created_at: float = dataclasses.field(default_factory=time.time)
  updated_at: float = dataclasses.field(default_factory=time.time)

  @property
  def latest_status(self) -> QaTurnStatus:
    """Returns the status of the most recent turn in this thread."""
    if not self.turns:
      return QaTurnStatus.DONE
    return self.turns[-1].status

  @property
  def opening_question(self) -> str:
    """Returns the first question in this thread, or empty string if empty."""
    return self.turns[0].question if self.turns else ""

  def completed_history(
      self, max_turns: int, exclude_turn_id: str | None = None
  ) -> list[dict[str, str]]:
    """Returns ordered prior completed `{question, answer}` pairs for this thread.

    Built dynamically at dequeue time so queued follow-up turn `k` receives
    turn `k-1`'s completed answer.

    Args:
      max_turns: Maximum number of most-recent completed turns to include.
      exclude_turn_id: Optional turn ID being executed (excluded from history).

    Returns:
      List of `{"question": ..., "answer": ...}` dicts.

    Usage Example:
      hist = thread.completed_history(max_turns=12)
    """
    completed: list[dict[str, str]] = []
    for turn in self.turns:
      if exclude_turn_id is not None and turn.turn_id == exclude_turn_id:
        continue
      if turn.status == QaTurnStatus.DONE and turn.answer.strip():
        completed.append({"question": turn.question, "answer": turn.answer})
    if max_turns > 0 and len(completed) > max_turns:
      return completed[-max_turns:]
    return completed

  def to_dict(self) -> dict[str, object]:
    """Serializes this thread into a JSON-compatible dictionary."""
    return {
        "thread_id": self.thread_id,
        "anchor_line": self.anchor_line,
        "created_at": self.created_at,
        "updated_at": self.updated_at,
        "turns": [t.to_dict() for t in self.turns],
    }

  @classmethod
  def from_dict(cls, raw: dict[str, object]) -> QaThread:
    """Deserializes a `QaThread` from a stored JSON dictionary."""
    raw_turns = raw.get("turns")
    turns: list[QaTurn] = []
    if isinstance(raw_turns, list):
      for item in raw_turns:
        if isinstance(item, dict):
          turns.append(QaTurn.from_dict(item))
    anchor = raw.get("anchor_line", 1)
    created = raw.get("created_at")
    updated = raw.get("updated_at")
    return cls(
        thread_id=str(raw.get("thread_id", uuid.uuid4().hex[:12])),
        anchor_line=int(anchor) if isinstance(anchor, int) and anchor >= 1 else 1,
        turns=turns,
        created_at=float(created) if isinstance(created, (int, float)) else 0.0,
        updated_at=float(updated) if isinstance(updated, (int, float)) else 0.0,
    )


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0005
@dataclasses.dataclass
class QaDocumentStore:
  """Container for all Q&A threads belonging to one canonical Markdown file."""

  filepath: str
  threads: list[QaThread] = dataclasses.field(default_factory=list)
  schema_version: int = 1

  def find_thread_for_line(self, anchor_line: int) -> QaThread | None:
    """Returns the most recent thread anchored at `anchor_line`, or `None`."""
    for thread in reversed(self.threads):
      if thread.anchor_line == anchor_line:
        return thread
    return None

  def create_thread(self, anchor_line: int) -> QaThread:
    """Creates and appends a new thread anchored at `anchor_line`."""
    now = time.time()
    thread = QaThread(
        thread_id=f"thr_{uuid.uuid4().hex[:10]}",
        anchor_line=max(1, anchor_line),
        created_at=now,
        updated_at=now,
    )
    self.threads.append(thread)
    return thread

  def get_thread_by_id(self, thread_id: str) -> QaThread | None:
    """Finds a thread by its `thread_id`, or returns `None`."""
    for thread in self.threads:
      if thread.thread_id == thread_id:
        return thread
    return None

  def anchor_lines(self) -> frozenset[int]:
    """Returns the set of 1-based raw source lines anchoring >= 1 thread."""
    return frozenset(t.anchor_line for t in self.threads if t.turns)


def default_qa_dir() -> str:
  """Returns the default Q&A sidecar directory (`~/.local/share/mdview/qa`)."""
  return os.path.join(os.path.expanduser("~"), mdview_constants.QA_REL_DIR)


def _qa_json_path(realpath: str, qa_dir: str) -> str:
  """Computes the deterministic sidecar JSON path for `realpath`."""
  digest = hashlib.sha256(realpath.encode("utf-8")).hexdigest()[:24]
  return os.path.join(qa_dir, f"{digest}.json")


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0005
def load_qa_store(
    filepath: str, qa_dir: str | None = None
) -> QaDocumentStore:
  """Loads persisted Q&A threads for `filepath`, returning empty store if absent.

  Args:
    filepath: Path to the open Markdown document.
    qa_dir: Optional directory override for Q&A JSON files.

  Returns:
    Loaded `QaDocumentStore`.

  Usage Example:
    store = load_qa_store("/path/to/doc.md")
  """
  realpath = os.path.realpath(filepath)
  target_dir = qa_dir or default_qa_dir()
  store_path = _qa_json_path(realpath, target_dir)
  if not os.path.isfile(store_path):
    return QaDocumentStore(filepath=realpath)
  try:
    with open(store_path, encoding="utf-8") as f:
      raw = json.load(f)
  except (OSError, json.JSONDecodeError):
    return QaDocumentStore(filepath=realpath)

  threads: list[QaThread] = []
  raw_threads = raw.get("threads") if isinstance(raw, dict) else None
  if isinstance(raw_threads, list):
    for item in raw_threads:
      if isinstance(item, dict):
        parsed = QaThread.from_dict(item)
        if parsed.turns:
          threads.append(parsed)
  return QaDocumentStore(filepath=realpath, threads=threads)


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0005
def save_qa_store(
    store: QaDocumentStore, qa_dir: str | None = None
) -> str | None:
  """Atomically persists `store` to disk (removing the file if threads empty).

  Args:
    store: `QaDocumentStore` to persist.
    qa_dir: Optional directory override for Q&A JSON files.

  Returns:
    Written JSON file path, or `None` if removed due to empty threads.

  Usage Example:
    save_qa_store(store)
  """
  realpath = os.path.realpath(store.filepath)
  target_dir = qa_dir or default_qa_dir()
  store_path = _qa_json_path(realpath, target_dir)
  if not store.threads:
    if os.path.exists(store_path):
      try:
        os.unlink(store_path)
      except OSError:
        pass
    return None

  os.makedirs(target_dir, exist_ok=True)
  payload = {
      "schema_version": store.schema_version,
      "filepath": realpath,
      "threads": [t.to_dict() for t in store.threads if t.turns],
  }
  fd, tmp_path = tempfile.mkstemp(prefix=".qa_", suffix=".tmp", dir=target_dir)
  try:
    with os.fdopen(fd, "w", encoding="utf-8") as f:
      json.dump(payload, f, indent=2, ensure_ascii=False)
      f.write("\n")
    os.replace(tmp_path, store_path)
  except OSError:
    try:
      os.unlink(tmp_path)
    except OSError:
      pass
    raise
  return store_path


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0005
def clear_qa_store(filepath: str, qa_dir: str | None = None) -> None:
  """Deletes the persisted Q&A sidecar file for `filepath` if present."""
  realpath = os.path.realpath(filepath)
  target_dir = qa_dir or default_qa_dir()
  store_path = _qa_json_path(realpath, target_dir)
  if os.path.exists(store_path):
    try:
      os.unlink(store_path)
    except OSError:
      pass


# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
def extract_bounded_excerpt(
    raw_lines: Sequence[str],
    anchor_line: int,
    max_lines: int = 40,
) -> str:
  """Extracts a bounded raw Markdown excerpt around `anchor_line`.

  Includes the nearest preceding Markdown heading (`# ...`) when it falls above
  the symmetric window so the backend always sees the section context.

  Args:
    raw_lines: Sequence of raw Markdown lines (0-indexed).
    anchor_line: 1-based raw source line number.
    max_lines: Maximum total lines to include in the returned excerpt.

  Returns:
    Line-numbered Markdown excerpt string.

  Usage Example:
    excerpt = extract_bounded_excerpt(doc.raw_lines, anchor_line=82, max_lines=40)
  """
  if not raw_lines:
    return ""
  budget = max(1, max_lines)
  total = len(raw_lines)
  idx = max(0, min(total - 1, anchor_line - 1))

  # Locate nearest preceding ATX heading.
  heading_idx: int | None = None
  for i in range(idx, -1, -1):
    stripped = raw_lines[i].lstrip()
    if stripped.startswith("#") and (
        len(stripped) == 1 or stripped[1] in ("#", " ", "\t")
    ):
      heading_idx = i
      break

  half = budget // 2
  start = max(0, idx - half)
  end = min(total, start + budget)
  if end - start < budget:
    start = max(0, end - budget)

  out_lines: list[str] = []
  if heading_idx is not None and heading_idx < start and budget >= 3:
    out_lines.append(f"L{heading_idx + 1}: {raw_lines[heading_idx]}")
    out_lines.append("...")
    # Keep total lines bounded to max_lines.
    window_budget = max(1, budget - 2)
    w_half = window_budget // 2
    start = max(heading_idx + 1, idx - w_half)
    end = min(total, start + window_budget)
    if end - start < window_budget:
      start = max(heading_idx + 1, end - window_budget)

  for line_idx in range(start, end):
    out_lines.append(f"L{line_idx + 1}: {raw_lines[line_idx]}")
  return "\n".join(out_lines)
