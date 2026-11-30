"""Unit and subprocess integration tests for the `mdview` Ask Q&A drawer."""

from __future__ import annotations

from collections.abc import Mapping
import os
import stat
import sys
import tempfile
import time
import unittest

_SCRIPTS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "scripts")
)
if _SCRIPTS_DIR not in sys.path:
  sys.path.insert(0, _SCRIPTS_DIR)

import mdview
import mdview_ask_client
import mdview_config
import mdview_qa_store
import mdview_tui
import tui_keybindings


class _FakeAskClient:
  """Deterministic in-memory stand-in for `AskSubprocessClient`."""

  def __init__(self, payload: Mapping[str, object]) -> None:
    self.payload = dict(payload)
    self.canceled = False
    self._closed = False
    self._pending_events: list[dict[str, object]] = []

  @property
  def is_closed(self) -> bool:
    return self._closed

  def poll_fds(self) -> list[int]:
    return []

  def drain_events(self) -> tuple[list[dict[str, object]], bool]:
    evs = list(self._pending_events)
    self._pending_events.clear()
    return evs, self._closed

  def cancel(self, grace_secs: float = 0.5) -> None:
    del grace_secs
    self.canceled = True
    self._closed = True


def _make_doc(line_count: int = 100) -> mdview.RenderedDocument:
  raw_lines = tuple(
      f"# Heading {i}" if i % 20 == 1 else f"Body line {i} content"
      for i in range(1, line_count + 1)
  )
  return mdview.RenderedDocument(
      lines=raw_lines,
      source_lines=tuple(range(1, line_count + 1)),
      upload_escapes=(),
      diagram_row_flags=tuple(False for _ in range(line_count)),
      raw_lines=raw_lines,
      collapse_spans=(),
  )


def _make_config(
    command: str | None = "fake-ask-cmd",
    compact_pct: int = 35,
    expanded_pct: int = 65,
    max_history: int = 12,
    max_excerpt: int = 20,
) -> mdview_config.MdviewConfig:
  keymap, _ = tui_keybindings.KeymapResolver(
      mdview_config.DEFAULT_KEYBINDING_SCHEMA
  ).resolve(None)
  return mdview_config.MdviewConfig(
      config_path=None,
      keymap=keymap,
      ask=mdview_config.AskSettings(
          command=command,
          compact_height_pct=compact_pct,
          expanded_height_pct=expanded_pct,
          max_history_turns=max_history,
          max_excerpt_lines=max_excerpt,
      ),
      warnings=(),
  )


class AskDrawerLayoutAndNavigationTests(unittest.TestCase):
  """Tests REQ-0001 and REQ-0002 layout, threads, navigation, and promotion."""

  def _build_controller(
      self,
      tmpdir: str,
      command: str | None = "fake-ask-cmd",
      term_rows: int = 40,
  ) -> tuple[mdview_tui.ViewerController, list[_FakeAskClient]]:
    doc_path = os.path.join(tmpdir, "design.md")
    with open(doc_path, "w", encoding="utf-8") as f:
      f.write("\n".join(_make_doc(100).raw_lines) + "\n")
    spawned: list[_FakeAskClient] = []

    def _spawn(cmd: str, payload: Mapping[str, object]) -> _FakeAskClient:
      del cmd
      client = _FakeAskClient(payload)
      spawned.append(client)
      return client

    ctrl = mdview_tui.ViewerController(
        filepath=doc_path,
        document=_make_doc(100),
        reviews_dir=os.path.join(tmpdir, "reviews"),
        qa_dir=os.path.join(tmpdir, "qa"),
        term_cols=100,
        term_rows=term_rows,
        config=_make_config(command=command),
        ask_spawn_fn=_spawn,  # type: ignore[arg-type]
    )
    return ctrl, spawned

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0001
  def test_opening_and_expanding_drawer_preserves_state_and_min_three_rows(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, _ = self._build_controller(tmpdir, term_rows=40)
      ctrl._jump_to_source_line(82)
      # Position caret in lower half of viewport so drawer shrink shifts scroll_top.
      ctrl.state.scroll_top = 55
      ctrl.state.cursor_row = 81
      ctrl._clamp_positions()
      orig_scroll_top = ctrl.state.scroll_top
      ctrl.state.comments[10] = "Keep this comment"
      full_vp = ctrl.viewport_height()

      ctrl.handle_key("a")
      self.assertEqual(ctrl.mode, mdview_tui.InputMode.ASK_INPUT)
      for ch in "Why line 82?":
        ctrl.handle_key(ch)
      ctrl.handle_key("\r")
      self.assertEqual(ctrl.mode, mdview_tui.InputMode.ASK_DRAWER)
      compact_vp = ctrl.viewport_height()
      self.assertLess(compact_vp, full_vp)
      self.assertGreaterEqual(compact_vp, 3)

      # Status event updates drawer header progress label (REQ-0004).
      ctrl.receive_ask_event({"type": "status", "message": "Scanning citations"})
      self.assertIn("Scanning citations", ctrl.render_frame())

      # Toggle expanded height (`z`).
      ctrl.handle_key("z")
      expanded_vp = ctrl.viewport_height()
      self.assertLess(expanded_vp, compact_vp)
      self.assertGreaterEqual(expanded_vp, 3)

      # Even on tiny terminals, >= 3 document rows remain visible.
      ctrl.resize(80, 10)
      self.assertGreaterEqual(ctrl.viewport_height(), 3)

      # Closing restores full viewport, caret at line 82, scroll_top, and comments.
      ctrl.resize(100, 40)
      ctrl.handle_key("ESC")
      self.assertEqual(ctrl.mode, mdview_tui.InputMode.NORMAL)
      self.assertEqual(ctrl.current_source_line(), 82)
      self.assertEqual(ctrl.state.scroll_top, orig_scroll_top)
      self.assertEqual(ctrl.state.comments, {10: "Keep this comment"})

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
  def test_followups_stay_in_line_thread_while_other_lines_fork_new_threads(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, spawned = self._build_controller(tmpdir)
      ctrl._jump_to_source_line(78)
      ctrl.handle_key("a")
      for ch in "First on 78":
        ctrl.handle_key(ch)
      ctrl.handle_key("\r")
      ctrl.receive_ask_event({"type": "done", "answer": "Answer 1"})

      # Follow-up via `a` in ask_drawer stays on L78 thread.
      ctrl.handle_key("a")
      for ch in "!Deep follow-up":
        ctrl.handle_key(ch)
      ctrl.handle_key("\r")
      self.assertEqual(len(ctrl.qa_store.threads), 1)
      self.assertEqual(ctrl.qa_store.threads[0].anchor_line, 78)
      self.assertEqual(len(ctrl.qa_store.threads[0].turns), 2)
      self.assertEqual(spawned[1].payload["mode"], "deep")
      self.assertEqual(spawned[1].payload["question"], "Deep follow-up")
      self.assertEqual(
          spawned[1].payload["history"],
          [{"question": "First on 78", "answer": "Answer 1"}],
      )
      ctrl.receive_ask_event({"type": "done", "answer": "Answer 2"})

      # Close drawer, move to L95, ask -> forks separate thread.
      ctrl.handle_key("ESC")
      ctrl._jump_to_source_line(95)
      ctrl.handle_key("a")
      for ch in "Question on 95":
        ctrl.handle_key(ch)
      ctrl.handle_key("\r")
      self.assertEqual(len(ctrl.qa_store.threads), 2)
      self.assertEqual(ctrl.qa_store.threads[1].anchor_line, 95)
      # Thread-scoped history excludes L78 turns.
      self.assertEqual(spawned[2].payload["history"], [])

      # `[` / `]` switches threads, `L` toggles Thread Index.
      self.assertEqual(ctrl.ask_thread_index, 1)
      ctrl.handle_key("[")
      self.assertEqual(ctrl.ask_thread_index, 0)
      ctrl.handle_key("L")
      self.assertTrue(ctrl.ask_index_view)
      frame = ctrl.render_frame()
      self.assertIn("Thread Index", frame)
      ctrl.handle_key("j")
      ctrl.handle_key("\r")
      self.assertFalse(ctrl.ask_index_view)
      self.assertEqual(ctrl.ask_thread_index, 1)

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0002 AskDrawerSession.promote_to_comment/provides[1] positive
  def test_promoting_thread_to_comment_preserves_qa_threads(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, _ = self._build_controller(tmpdir)
      ctrl._jump_to_source_line(82)
      ctrl.submit_question("Clarify step 3", anchor_line=82)
      ctrl.receive_ask_event({"type": "done", "answer": "Step 3 flushes cache."})
      ctrl.mode = mdview_tui.InputMode.ASK_DRAWER
      old_thread_count = len(ctrl.qa_store.threads)

      ctrl.handle_key("c")
      self.assertEqual(ctrl.mode, mdview_tui.InputMode.COMMENT)
      self.assertEqual(ctrl.current_source_line(), 82)
      for ch in "Document cache flush explicitly":
        ctrl.handle_key(ch)
      ctrl.handle_key("\r")
      self.assertEqual(ctrl.state.comments[82], "Document cache flush explicitly")
      self.assertEqual(len(ctrl.qa_store.threads), old_thread_count)

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0002 AskDrawerSession.promote_to_comment/requires[1] negative
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0002 AskDrawerSession.promote_to_comment/requires[2] negative
  def test_promote_to_comment_noop_when_threads_empty(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, _ = self._build_controller(tmpdir)
      ctrl.mode = mdview_tui.InputMode.ASK_DRAWER
      ctrl.handle_key("c")
      self.assertEqual(ctrl.mode, mdview_tui.InputMode.ASK_DRAWER)
      self.assertEqual(ctrl.state.comments, {})

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.submit_question/requires[1] negative
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.submit_question/requires[2] negative
  def test_empty_or_bang_only_input_and_invalid_line_are_not_submitted(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, spawned = self._build_controller(tmpdir)
      self.assertIsNone(ctrl.submit_question("Valid?", anchor_line=0))
      ctrl.handle_key("a")
      for ch in "  !   ":
        ctrl.handle_key(ch)
      ctrl.handle_key("\r")
      self.assertEqual(ctrl.mode, mdview_tui.InputMode.NORMAL)
      self.assertEqual(len(spawned), 0)
      self.assertEqual(len(ctrl.qa_store.threads), 0)

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
  def test_unconfigured_backend_blocks_ask_input_with_actionable_notice(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, _ = self._build_controller(tmpdir, command=None)
      ctrl.handle_key("a")
      self.assertEqual(ctrl.mode, mdview_tui.InputMode.NORMAL)
      self.assertIn("MDVIEW_ASK_CMD", ctrl.flash_message)


class AskDrawerQueueCancelAndIsolationTests(unittest.TestCase):
  """Tests REQ-0003 FIFO queueing/cancel and REQ-0005 persistence isolation."""

  def _build_controller(
      self, tmpdir: str
  ) -> tuple[mdview_tui.ViewerController, list[_FakeAskClient]]:
    doc_path = os.path.join(tmpdir, "plan.md")
    with open(doc_path, "w", encoding="utf-8") as f:
      f.write("\n".join(_make_doc(100).raw_lines) + "\n")
    spawned: list[_FakeAskClient] = []

    def _spawn(cmd: str, payload: Mapping[str, object]) -> _FakeAskClient:
      del cmd
      client = _FakeAskClient(payload)
      spawned.append(client)
      return client

    ctrl = mdview_tui.ViewerController(
        filepath=doc_path,
        document=_make_doc(100),
        reviews_dir=os.path.join(tmpdir, "reviews"),
        qa_dir=os.path.join(tmpdir, "qa"),
        term_cols=100,
        term_rows=40,
        config=_make_config(),
        ask_spawn_fn=_spawn,  # type: ignore[arg-type]
    )
    return ctrl, spawned

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession/rules[1] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.submit_question/provides[1] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.submit_question/provides[2] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.receive_event/provides[1] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.receive_event/provides[2] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.receive_event/provides[3] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.receive_event/provides[4] positive
  def test_queueing_second_question_and_auto_dequeuing_on_completion(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, spawned = self._build_controller(tmpdir)
      t1 = ctrl.submit_question("First question", anchor_line=42)
      self.assertIsNotNone(t1)
      self.assertTrue(ctrl.ask_in_flight)
      self.assertEqual(ctrl.ask_queued_count, 0)

      # Queue second question on L98 while first is streaming.
      t2 = ctrl.submit_question("Second question", anchor_line=98)
      self.assertIsNotNone(t2)
      assert t2 is not None
      self.assertEqual(t2.status, mdview_qa_store.QaTurnStatus.QUEUED)
      self.assertEqual(ctrl.ask_queued_count, 1)
      self.assertEqual(len(spawned), 1)

      # Closing drawer shows background streaming + queue count in status bar.
      ctrl.mode = mdview_tui.InputMode.NORMAL
      frame = ctrl.render_frame()
      self.assertIn("ASK… +1", frame)

      # Non-terminal delta keeps in_flight True.
      ctrl.receive_ask_event({"type": "delta", "text": "Part 1"})
      self.assertTrue(ctrl.ask_in_flight)
      # Completing turn 1 shrinks queue and starts turn 2.
      ctrl.receive_ask_event({"type": "done"})
      self.assertEqual(len(spawned), 2)
      self.assertTrue(ctrl.ask_in_flight)
      self.assertEqual(ctrl.ask_queued_count, 0)
      self.assertEqual(t2.status, mdview_qa_store.QaTurnStatus.STREAMING)
      self.assertEqual(ctrl.unread_ask_answers, 1)

      # Completing turn 2 makes session idle with empty queue.
      ctrl.receive_ask_event({"type": "done", "answer": "Answer 2"})
      self.assertFalse(ctrl.ask_in_flight)
      self.assertEqual(ctrl.ask_queued_count, 0)
      self.assertEqual(ctrl.unread_ask_answers, 2)
      self.assertIn("ASK:2 new", ctrl.render_frame())

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.cancel_inflight/provides[1] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.cancel_inflight/provides[2] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.cancel_inflight/provides[3] positive
  def test_canceling_inflight_preserves_partial_text_and_advances_queue(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, spawned = self._build_controller(tmpdir)
      t1 = ctrl.submit_question("Turn 1", anchor_line=10)
      t2 = ctrl.submit_question("Turn 2", anchor_line=20)
      assert t1 is not None and t2 is not None
      ctrl.receive_ask_event({"type": "delta", "text": "Partial answer"})
      ctrl.mode = mdview_tui.InputMode.ASK_DRAWER

      # Cancel while turn 2 is queued -> shrinks queue and launches turn 2.
      ctrl.handle_key("\x03")  # C-c
      self.assertTrue(spawned[0].canceled)
      self.assertEqual(t1.status, mdview_qa_store.QaTurnStatus.CANCELED)
      self.assertEqual(t1.answer, "Partial answer")
      self.assertTrue(ctrl.ask_in_flight)
      self.assertEqual(ctrl.ask_queued_count, 0)
      self.assertEqual(len(spawned), 2)
      self.assertEqual(t2.status, mdview_qa_store.QaTurnStatus.STREAMING)

      # Cancel when queue is empty -> becomes idle with empty queue.
      ctrl.handle_key("\x03")
      self.assertFalse(ctrl.ask_in_flight)
      self.assertEqual(ctrl.ask_queued_count, 0)

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.receive_event/requires[1] negative
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0003 AskDrawerSession.cancel_inflight/requires[1] negative
  def test_receive_event_and_cancel_inflight_when_idle_are_safe_noops(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, _ = self._build_controller(tmpdir)
      self.assertFalse(ctrl.ask_in_flight)
      ctrl.receive_ask_event({"type": "delta", "text": "ignored"})
      self.assertFalse(ctrl.cancel_inflight_ask())
      self.assertFalse(ctrl.ask_in_flight)
      self.assertEqual(ctrl.ask_queued_count, 0)

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0003
  def test_deleting_thread_with_streaming_and_queued_followup_advances_cleanly(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, spawned = self._build_controller(tmpdir)
      t1 = ctrl.submit_question("T1 streaming", anchor_line=10)
      assert t1 is not None
      thr1_id = ctrl.qa_store.threads[0].thread_id
      # Queue a follow-up on the SAME thread AND a question on another thread.
      ctrl.submit_question("T1 queued followup", anchor_line=10, target_thread_id=thr1_id)
      t3 = ctrl.submit_question("T2 queued", anchor_line=30)
      assert t3 is not None
      # Delete thread 1 from index view while it owns both active + queued turns.
      ctrl.mode = mdview_tui.InputMode.ASK_DRAWER
      ctrl.ask_index_view = True
      ctrl.ask_index_cursor = 0
      ctrl.handle_key("x")
      self.assertTrue(spawned[0].canceled)
      self.assertEqual(len(ctrl.qa_store.threads), 1)
      self.assertEqual(ctrl.qa_store.threads[0].anchor_line, 30)
      # Must advance directly to T2, NOT the deleted thread's queued follow-up!
      self.assertEqual(len(spawned), 2)
      self.assertEqual(spawned[1].payload["question"], "T2 queued")
      self.assertEqual(t3.status, mdview_qa_store.QaTurnStatus.STREAMING)

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0005
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0005 AskDrawerSession.export_review_feedback/provides[1] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0005 AskDrawerSession.export_review_feedback/provides[2] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0005 AskDrawerSession.clear_qa/provides[1] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0005 AskDrawerSession.clear_qa/provides[2] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0005 AskDrawerSession.clear_qa/provides[3] positive
  # Verifies: docs/openspec/specs/ask_drawer/spec.md#req-0005 AskDrawerSession.clear_qa/provides[4] positive
  def test_feedback_export_and_clear_isolate_reviews_from_qa_and_gutter_precedence(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      ctrl, spawned = self._build_controller(tmpdir)
      ctrl.state.comments[12] = "Fix typo here"
      ctrl._persist()
      ctrl.submit_question("Q on 12", anchor_line=12)
      ctrl.receive_ask_event({"type": "done", "answer": "Ans 12"})
      ctrl.submit_question("Q on 82", anchor_line=82)
      ctrl.receive_ask_event({"type": "done", "answer": "Ans 82"})

      # Gutter precedence: L12 shows review comment `●`, L82 shows Q&A `?`.
      gutter_12 = ctrl._format_gutter(11, 12, is_caret=False)
      gutter_82 = ctrl._format_gutter(81, 82, is_caret=False)
      self.assertIn("●", gutter_12)
      self.assertNotIn("?", gutter_12)
      self.assertIn("?", gutter_82)

      # Exiting with `q` exports ONLY the L12 review comment, never Q&A threads.
      outcome = ctrl.handle_key("q")
      self.assertIsNotNone(outcome)
      assert outcome is not None
      self.assertIn("L12: Fix typo here", outcome.feedback_text)
      self.assertNotIn("Q on 12", outcome.feedback_text)
      self.assertNotIn("Ans 82", outcome.feedback_text)

      # Reopening restores both Q&A threads.
      reopened = mdview_qa_store.load_qa_store(
          ctrl.filepath, qa_dir=ctrl.qa_dir
      )
      self.assertEqual(len(reopened.threads), 2)

      # Start an in-flight + queued turn, then verify clear_all_qa resets all
      # Q&A state while preserving review comments.
      ctrl.submit_question("Active Q", anchor_line=50)
      ctrl.submit_question("Queued Q", anchor_line=60)
      self.assertTrue(ctrl.ask_in_flight)
      self.assertEqual(ctrl.ask_queued_count, 1)
      ctrl.clear_all_qa()
      self.assertTrue(spawned[-1].canceled)
      self.assertEqual(len(ctrl.qa_store.threads), 0)
      self.assertEqual(ctrl.ask_queued_count, 0)
      self.assertFalse(ctrl.ask_in_flight)
      self.assertEqual(ctrl.state.comments, {12: "Fix typo here"})


class AskSubprocessClientIntegrationTests(unittest.TestCase):
  """Tests real subprocess NDJSON streaming, malformed lines, stderr, and killpg."""

  def _write_script(self, tmpdir: str, name: str, body: str) -> str:
    path = os.path.join(tmpdir, name)
    with open(path, "w", encoding="utf-8") as f:
      f.write("#!/usr/bin/env python3\n" + body)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
    return path

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
  def test_parse_backend_command_expands_tilde_paths(self) -> None:
    home = os.path.expanduser("~")
    argv = mdview_ask_client.parse_backend_command(
        "python3 ~/.googlerc.d/bin/mdview-jetski-ask --flag"
    )
    self.assertEqual(
        argv,
        ("python3", os.path.join(home, ".googlerc.d/bin/mdview-jetski-ask"), "--flag"),
    )
    direct = mdview_ask_client.parse_backend_command(
        "~/.googlerc.d/bin/mdview-jetski-ask"
    )
    self.assertEqual(
        direct, (os.path.join(home, ".googlerc.d/bin/mdview-jetski-ask"),)
    )

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
  def test_streams_ndjson_and_ignores_malformed_stdout_lines(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      script = self._write_script(
          tmpdir,
          "ok_backend.py",
          (
              "import json, sys\n"
              "req = json.loads(sys.stdin.readline())\n"
              "print('not json noise', flush=True)\n"
              "print(json.dumps({'type': 'status', 'message': 'reading'}), flush=True)\n"
              "print(json.dumps({'type': 'delta', 'text': 'Hello '}), flush=True)\n"
              "print(json.dumps({'type': 'delta', 'text': req['question']}), flush=True)\n"
              "print(json.dumps({'type': 'done', 'metadata': {'mode': req['mode']}}), flush=True)\n"
          ),
      )
      payload = mdview_ask_client.build_ask_request_payload(
          thread_id="thr_1",
          filepath=os.path.join(tmpdir, "doc.md"),
          line=5,
          excerpt="L5: hello",
          question="world",
          mode="fast",
          session_dir=None,
          history=(),
      )
      client = mdview_ask_client.AskSubprocessClient.spawn(script, payload)
      all_events: list[dict[str, object]] = []
      deadline = time.monotonic() + 5.0
      while time.monotonic() < deadline:
        evs, finished = client.drain_events()
        all_events.extend(evs)
        if finished:
          break
        time.sleep(0.02)
      self.assertTrue(client.is_closed)
      types = [e["type"] for e in all_events]
      self.assertEqual(types, ["status", "delta", "delta", "done"])
      self.assertEqual(all_events[2]["text"], "world")

  # Governing: docs/openspec/specs/ask_drawer/spec.md#req-0004
  def test_nonzero_exit_without_error_event_surfaces_stderr_summary(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      script = self._write_script(
          tmpdir,
          "fail_backend.py",
          (
              "import sys\n"
              "sys.stdin.read()\n"
              "sys.stderr.write('boom: auth expired\\n')\n"
              "sys.exit(1)\n"
          ),
      )
      payload = mdview_ask_client.build_ask_request_payload(
          thread_id="thr_1",
          filepath=os.path.join(tmpdir, "doc.md"),
          line=5,
          excerpt="L5: hello",
          question="world",
          mode="fast",
          session_dir=None,
          history=(),
      )
      client = mdview_ask_client.AskSubprocessClient.spawn(script, payload)
      all_events: list[dict[str, object]] = []
      deadline = time.monotonic() + 5.0
      while time.monotonic() < deadline:
        evs, finished = client.drain_events()
        all_events.extend(evs)
        if finished:
          break
        time.sleep(0.02)
      self.assertTrue(client.is_closed)
      self.assertEqual(len(all_events), 1)
      self.assertEqual(all_events[0]["type"], "error")
      self.assertIn("auth expired", str(all_events[0]["message"]))


if __name__ == "__main__":
  unittest.main()
