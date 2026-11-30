<!--
sdd_spec_id: docs/openspec/specs/ask_drawer/spec.md
sdd_implements: None
sdd_extends: None
sdd_uses: docs/openspec/specs/config/spec.md
sdd_level: COMPONENT
sdd_cujspec_product: None
-->

# mdview Ask Q&A Drawer and Backend Protocol

**Implements Spec:** None

**Extends Spec:** None

**Uses Spec:** [mdview TOML Configuration and Keybindings](../config/spec.md)

## Overview

`mdview` currently supports a batch review workflow: users annotate Markdown
lines, exit the viewer, and paste formatted feedback into an external coding
agent. When reading complex design documents or plans, users often need quick
clarifying answers about a specific line or section — sometimes across several
follow-up turns on the same line, or across multiple lines in parallel — before
deciding what review feedback to write.

This specification defines an interactive, docked bottom Q&A drawer inside
`mdview` organized around per-line conversation threads, FIFO question
queueing, configurable keybindings, and a pluggable subprocess protocol
(`MDVIEW_ASK_CMD`) that streams answers without leaving the document or
polluting exported review comments.

## Requirements

### REQ-0001: Docked Q&A drawer layout and viewport preservation {#req-0001}

*   **CUJ UUID:** None

Opening the Q&A drawer MUST dock it at the bottom of the terminal by reducing
the document viewport height while preserving rendered line indexing and
existing inline graphics placements (such as Kitty virtual placements) above the
separator bar.

The viewer MUST support toggling the Q&A drawer between a compact height
(default 35% of terminal rows) and an expanded height (default 65% of terminal
rows), configurable via [config/spec.md](../config/spec.md), while always
retaining at least 3 visible document viewport rows.

Opening, resizing, or closing the Q&A drawer MUST preserve the document caret
position, scroll offset, raw-vs-rendered view mode, and all draft review
comments.

#### Scenario: Opening and expanding drawer preserves document state

-   **WHEN** the user is positioned at line 82 in rendered view with a Mermaid
    diagram visible and opens the Q&A drawer, then toggles expanded height
-   **THEN** the document viewport shrinks above the separator without
    corrupting diagram rows, at least 3 document rows remain visible, and
    closing the drawer restores the full viewport at line 82

### REQ-0002: Keybindings, per-line threads, and comment promotion {#req-0002}

*   **CUJ UUID:** None

All keybindings below MUST be registered as named semantic actions configurable
via [config/spec.md](../config/spec.md); keys listed here are defaults.

Q&A conversations MUST be organized into per-document **threads**, where each
thread has a unique `thread_id`, a 1-based raw source `anchor_line`, and an
ordered list of Q&A turns (`question`, `mode`, `status`, `answer`).

In `normal` mode:

-   `ask` (default `a`) MUST open the Q&A drawer with question input focused:
    if a thread already exists anchored to the current line `L<N>`, the prompt
    MUST target that existing thread for a follow-up turn; otherwise it MUST
    target a new thread anchored to `L<N>`.
-   `toggle_ask_drawer` (default `t`) MUST open the Q&A drawer in browse mode
    when at least one thread exists for the document, or display a status hint
    when no Q&A threads exist yet.

In `ask_input` mode:

-   Prefixing the question text with `!` MUST request `deep` mode and strip the
    leading `!` before sending; all other questions MUST request `fast` mode.
-   `submit` (default `Enter`) MUST submit or enqueue the question when the
    trimmed text (after stripping any leading `!`) is non-empty; whitespace-only
    or `!`-only input MUST NOT be submitted and MUST return to browse mode (or
    normal mode if no threads exist).
-   `external_editor` (default `C-g`) MUST open the external editor (mirroring
    inline comment mode) for composing or editing multi-line questions.
-   `cancel` (default `Esc`) MUST cancel input without submitting, returning to
    browse mode if threads exist or normal mode otherwise.

In `ask_drawer` browse mode:

-   `scroll_down` / `scroll_up` / `half_down` / `half_up` / `page_down` /
    `page_up` (defaults `j`/`Down`/`C-n`, `k`/`Up`/`C-p`, `d`, `u`, `PgDn`,
    `PgUp`) MUST scroll the active thread's turns vertically.
-   `prev_thread` / `next_thread` (defaults `[`, `]`) MUST switch between
    threads in the document, displaying the active thread's position, anchor
    line, turn count, and live status in the drawer header.
-   `prev_turn` / `next_turn` (defaults `{`, `}`) MUST jump the drawer scroll
    position to the previous or next turn within the active thread.
-   `toggle_thread_index` (default `L`) MUST toggle a compact thread-index list
    inside the drawer showing each thread's anchor line, status (`DONE`,
    `STREAMING`, `QUEUED`, `CANCELED`, `ERROR`), turn count, and opening
    question so the user can jump directly to any thread (`Enter`) without
    linear scrolling.
-   `jump_to_anchor` (default `Enter` in thread view) MUST close the drawer to
    normal mode and move the document caret to the active thread's
    `anchor_line`.
-   `ask_followup` (default `a`) MUST open `ask_input` to append a follow-up
    turn to the active thread.
-   `new_thread` (default `N`) MUST open `ask_input` to start a fresh thread
    anchored to the current document caret line, even if that line already has
    a thread.
-   `promote_to_comment` (default `c`) MUST jump the document caret to the
    active thread's `anchor_line` and enter `comment` mode for that line
    without modifying Q&A threads.
-   `toggle_height` (default `z`) MUST toggle compact vs. expanded drawer
    height.
-   `delete_entry` (default `x`) MUST delete the selected queued turn (without
    disturbing an active stream on another turn) or delete the selected thread
    (removing any `QUEUED` turns belonging to that thread from the FIFO queue);
    if deleting a thread containing the currently streaming turn, the viewer
    MUST first cancel and terminate the active backend process cleanly (per
    [REQ-0003](#req-0003)).
-   `clear_all` (default `X`) MUST cancel any active stream, clear all queued
    turns, and delete all Q&A threads for the current document without
    modifying draft review comments.
-   `close` (defaults `Esc`, `t`, `q`) MUST close the drawer and return to
    normal mode.

```ais
contract AskDrawerSession.promote_to_comment
  goal: "Create or edit a review comment from a thread anchor"
  requires:
    - idx >= 0
    - idx < size(self.threads)
  provides:
    - self.threads == old(self.threads)
```

#### Scenario: Follow-ups stay in line thread while other lines fork new threads

-   **WHEN** the user asks a question on `L78`, asks a follow-up on `L78`, then
    moves to `L201` and presses `a`
-   **THEN** the first two questions belong to a single thread anchored at
    `L78`, the third creates a separate thread anchored at `L201`, and `[` / `]`
    or `L` switches cleanly between the two threads

#### Scenario: Promoting an answered thread into a review comment

-   **WHEN** the user selects a thread anchored to `L82` in the Q&A drawer and
    presses `c`
-   **THEN** the document caret moves to `L82`, inline comment input opens for
    `L82`, and saving the comment writes to the document's review comments
    without removing the Q&A thread

### REQ-0003: Non-blocking streaming, FIFO queueing, and cancel {#req-0003}

*   **CUJ UUID:** None

Submitting a question MUST execute asynchronously so document navigation,
drawer scrolling, and terminal resize events remain responsive while answers
stream.

The viewer MUST execute at most one backend process at a time, while supporting
FIFO queueing of additional questions submitted during an active stream:

-   If no backend process is running, a submitted question MUST start streaming
    immediately (`status = STREAMING`).
-   If a backend process is already running, a submitted question MUST be
    appended to its target thread with `status = QUEUED` and enqueued in FIFO
    order instead of being rejected.
-   When the active turn reaches any terminal state (`DONE`, `ERROR`, or
    `CANCELED`), the viewer MUST automatically dequeue and launch the next
    `QUEUED` turn.

Closing the Q&A drawer while turns are streaming or queued MUST allow execution
to continue in the background and display an indicator in the bottom status bar
showing streaming and queued counts (for example, `ASK… +2`). When background
turns finish while the drawer is closed, the status bar MUST indicate unread
completed answers until the user opens the drawer.

Pressing `cancel_inflight` (default `C-c`) in the Q&A drawer while a turn is
streaming MUST terminate only the active backend process cleanly (`SIGTERM`,
escalating to `SIGKILL` after a short grace period), mark that turn `CANCELED`
while preserving any partial text, keep the viewer open, and advance to the
next `QUEUED` turn if one exists. Exiting the viewer MUST terminate any active
backend process cleanly and mark unfinished streaming/queued turns canceled.

```ais
invariant AskDrawerSession
  implements: [REQ-0003]
  rules:
    - !self.in_flight ==> empty(self.queue)

contract AskDrawerSession.submit_question
  goal: "Start streaming when idle, or append to FIFO queue when busy"
  requires:
    - line >= 1
    - size(question) > 0
  provides:
    - old(self.in_flight) ==> size(self.queue) == size(old(self.queue)) + 1
    - !self.in_flight ==> empty(self.queue)

contract AskDrawerSession.receive_event
  goal: "Append streamed deltas or finalize turn and advance FIFO queue"
  requires:
    - self.in_flight == true
  provides:
    - !event_is_terminal(event) ==> self.in_flight == true
    - event_is_terminal(event) && empty(old(self.queue)) ==> !self.in_flight
    - event_is_terminal(event) && !empty(old(self.queue)) ==> queue_shrunk(self)
    - !self.in_flight ==> empty(self.queue)

contract AskDrawerSession.cancel_inflight
  goal: "Cancel active backend turn, preserve partial text, and advance queue"
  requires:
    - self.in_flight == true
  provides:
    - empty(old(self.queue)) ==> !self.in_flight
    - !empty(old(self.queue)) ==> size(self.queue) < size(old(self.queue))
    - !self.in_flight ==> empty(self.queue)
```

#### Scenario: Queueing a second question while the first is streaming

-   **WHEN** a question on `L42` is streaming and the user scrolls to `L98`,
    presses `a`, and submits a second question
-   **THEN** the `L98` question is created in a new thread with status
    `QUEUED`, the `L42` stream continues uninterrupted, and once `L42` finishes
    the `L98` turn starts streaming automatically

#### Scenario: Canceling an active turn advances the queue

-   **WHEN** turn 1 is streaming and turn 2 is queued, and the user presses
    `C-c` in the Q&A drawer
-   **THEN** turn 1's backend process is terminated cleanly, turn 1 is marked
    `CANCELED` with partial text preserved, and turn 2 begins streaming

### REQ-0004: Pluggable backend protocol (`MDVIEW_ASK_CMD`) {#req-0004}

*   **CUJ UUID:** None

The viewer MUST resolve the Q&A backend command from `MDVIEW_ASK_CMD` (or
`[ask].command` from [config/spec.md](../config/spec.md)) using POSIX shell
tokenization. When no backend command is configured or tokenization fails,
pressing `a` MUST NOT open `ask_input` and MUST display an actionable
configuration notice in the status line. If spawning the backend fails, the
viewer MUST mark the turn `ERROR`, clear the active process slot, and advance
any remaining queued turn cleanly.

For each executed turn, the viewer MUST write exactly one UTF-8 JSON object
terminated by a newline to the backend's `stdin` and close `stdin`:

-   `protocol_version`: integer `1`.
-   `thread_id`: stable string identifier of the Q&A thread.
-   `file`: canonical filesystem path of the open Markdown document.
-   `line`: 1-based anchored raw source line integer of the thread.
-   `excerpt`: bounded raw Markdown excerpt around `line`, including the
    nearest preceding Markdown heading when one exists.
-   `question`: trimmed question text with any leading `!` mode prefix removed.
-   `mode`: `"fast"` or `"deep"`.
-   `session_dir`: optional path string to an associated external agent
    artifact directory if detected, or `null`.
-   `history`: ordered array of prior completed `{question, answer}` turns
    belonging to `thread_id` (capped to `max_history_turns`), excluding turns
    from unrelated threads so follow-up context stays focused on `thread_id`.

The viewer MUST parse newline-delimited JSON (NDJSON) UTF-8 event objects from
the backend's `stdout`:

-   `{"type": "status", "message": "<text>"}`: updates the transient progress
    label in the drawer header.
-   `{"type": "delta", "text": "<chunk>"}`: appends incremental answer text to
    the active turn in arrival order.
-   `{"type": "done", "answer": "<text>", "metadata": {...}}`: marks the active
    turn `DONE`. Both `answer` and `metadata` are optional; if no `delta`
    events were emitted and `answer` is non-empty, the viewer MUST populate the
    turn answer from `answer`.
-   `{"type": "error", "message": "<text>"}`: marks the active turn `ERROR` and
    renders `message` in the drawer.

Malformed or unrecognized lines on `stdout` MUST be ignored without crashing
the viewer. Output on `stderr` MUST NOT corrupt the terminal display. When the
backend process terminates without emitting a `done` or `error` event, the
viewer MUST finalize the active slot (and advance the queue): if it exited `0`
after emitting non-empty `delta` text, it MUST mark the turn `DONE`; otherwise
it MUST mark the turn `ERROR` and surface a bounded summary of `stderr` (or the
exit code).

#### Scenario: Non-zero backend exit without error event

-   **WHEN** the backend writes diagnostic text to `stderr` and exits with
    status `1` without emitting a `done` or `error` NDJSON event
-   **THEN** the viewer marks the active turn `ERROR` with the captured
    `stderr` summary, starts any next queued turn, and keeps the TUI intact

### REQ-0005: Separate Q&A persistence and feedback isolation {#req-0005}

*   **CUJ UUID:** None

Q&A threads MUST be persisted per document independently of draft review
comments so that clearing review comments (`X` in normal mode) or approving a
document (`A`) does not delete Q&A threads, and clearing Q&A threads (`X` in
the Q&A drawer) MUST NOT modify draft review comments.

Q&A threads MUST NOT be included in exported review feedback blocks or approval
messages copied to the clipboard on exit.

In the document gutter, any source line that anchors at least one Q&A thread
and has no review comment MUST display a distinct `?` indicator. When a source
line has both a review comment and a Q&A thread, the review comment badge (`●`
or comment count) MUST take precedence.

```ais
contract AskDrawerSession.clear_qa
  goal: "Cancel active/queued work and clear Q&A without touching reviews"
  provides:
    - empty(self.threads)
    - empty(self.queue)
    - self.in_flight == false
    - self.review_comments == old(self.review_comments)

contract AskDrawerSession.export_review_feedback
  goal: "Export only draft review comments, never Q&A threads"
  provides:
    - result.qa_count == 0
    - result.comments == self.review_comments
```

#### Scenario: Exporting feedback isolates review comments from Q&A threads

-   **WHEN** a document has a draft review comment on `L12` and Q&A threads
    anchored at `L12` and `L82`, and the user exits with `q`
-   **THEN** the exported review feedback contains only the `L12` review
    comment, the gutter previously showed `●` on `L12` and `?` on `L82`, and
    reopening the document restores both Q&A threads
