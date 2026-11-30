<!--
sdd_spec_id: docs/openspec/specs/ask_drawer/spec.md
sdd_implements: None
sdd_extends: None
sdd_uses: docs/openspec/specs/config/spec.md
sdd_level: COMPONENT
-->

# Design: mdview Ask Q&A Drawer and Backend Protocol

## Context

[spec.md](spec.md) defines an interactive Q&A drawer, per-line thread model,
FIFO question queue, and pluggable backend protocol (`MDVIEW_ASK_CMD`) for
`mdview`, using configurable keybindings from
[config/spec.md](../config/spec.md).

`mdview_tui` is a standalone, portable repository that must remain usable
outside Google with zero Google-internal runtime dependencies. The primary Q&A
integration target is Jetski / Antigravity: we do not want to spend extra
effort supporting arbitrary AI vendors, though a thin subprocess boundary
naturally avoids artificially locking out other backends. Its raw-TTY viewer
renders synchronized frames (`CSI ? 2026 h/l`) with Kitty `U+10EEEE` virtual
image placements and already drives input and `SIGWINCH` resize signals through
a single-threaded `select` event loop.

## Goals / Non-Goals

### Goals

-   Allow users to ask clarifying questions — including multi-turn follow-ups
    on a single line and queued questions across multiple lines — without
    leaving the document or losing scroll position.
-   Keep `mdview_tui` strictly free of Google-internal dependencies so it runs
    cleanly outside Google, while giving Jetski / Antigravity a straightforward
    versioned JSON / NDJSON subprocess boundary (`MDVIEW_ASK_CMD`) that does
    not artificially preclude other backends.
-   Keep third-party dependencies minimal by default, introducing external
    packages only when they substantially cut complexity, improve performance,
    or reduce ongoing maintenance.
-   Keep exploratory Q&A threads strictly isolated from actionable review
    drafts.

### Non-Goals

-   Rendering inline Q&A threads interleaved between document rows.
-   Spending extra engineering effort on multi-vendor AI abstractions or
    compatibility guarantees for providers other than Jetski / Antigravity.
-   Embedding Google-internal tooling, authentication, or proprietary CLI
    binaries inside `mdview_tui`. Tighter coupling to Jetski / Antigravity
    conventions or CLI flags is only acceptable if it reduces complexity, toil,
    or implementation effort by a large margin without breaking non-Google
    portability.
-   Executing multiple backend subprocesses concurrently (FIFO queueing avoids
    API quota bursts and interleaved terminal redraw churn while keeping UX
    non-blocking).

## Decisions

### Decision 1: Docked bottom drawer with per-line threads and Thread Index

-   **Choice**: Render Q&A in a docked bottom drawer that shrinks the document
    viewport height, grouping follow-ups into per-anchor `QaThread` objects
    with `[` / `]` thread switching, `{` / `}` turn jumping, and an `L`
    Thread Index list view.
-   **Rationale**: Keeps rendered source-line mapping and Kitty `U+10EEEE`
    placements untouched, keeps multi-turn context on `L78` isolated from
    unrelated questions on `L201`, and solves queued-answer navigation cleanly
    without forcing the user to scroll linearly across unrelated answers.
-   **Alternatives considered**:
    -   *Flat chronological Q&A list*: Mixes follow-ups from `L78` with new
        questions from `L201`, polluting backend prompt history and making it
        harder to revisit a specific line's full discussion.
    -   *Inline expandable comment threads inside the document body*: Requires
        re-indexing document rows and re-slicing Kitty image rows on every
        streamed chunk and couples ephemeral Q&A to the review-comment store.

### Decision 2: FIFO question queue over single-in-flight rejection

-   **Choice**: Allow submitting new questions while a turn is streaming by
    creating a `QUEUED` turn on the target thread and draining a FIFO queue
    one subprocess at a time as each active turn finishes or is canceled.
-   **Rationale**: Readers naturally spot a second question further down the
    document while waiting for the first answer. Queueing lets them capture the
    question immediately with zero interruption, keeps at most one child
    process alive, and surfaces all pending/completed states clearly in the
    Thread Index (`L`).
-   **Alternatives considered**:
    -   *Rejecting new questions while one is in flight*: Forces the user to
        wait or lose their train of thought while reading.
    -   *Running parallel backend subprocesses*: Complicates cancellation UX,
        multiplies memory/quota load, and adds race conditions on follow-ups in
        the same thread.

### Decision 3: Pluggable `MDVIEW_ASK_CMD` subprocess with JSON/NDJSON pipes

-   **Choice**: Spawn the configured backend command per turn, passing a
    versioned JSON request (`thread_id`, `file`, `line`, `excerpt`, `question`,
    `mode`, `session_dir`, thread-scoped `history`) on `stdin` and reading
    NDJSON events from non-blocking `stdout` inside the viewer's existing
    `select` event loop.
-   **Rationale**:
    -   *Zero Google-internal dependencies (hard constraint)*: Keeps
        `mdview_tui` usable outside Google and avoids depending on internal
        tools that are often less capable or harder to maintain than standard
        external alternatives.
    -   *Pragmatic dependency footprint*: Staying on Python stdlib is a nice
        benefit as long as the cost is low, though third-party packages remain
        acceptable whenever they significantly reduce complexity, improve
        performance, or lower future maintenance burden.
    -   *Focused on Jetski / Antigravity without artificial lock-in*: Gives
        Jetski / Antigravity a clean integration point without investing in
        multi-vendor abstraction layers, while still allowing direct Jetski /
        Antigravity shortcuts if they ever eliminate a large margin of
        complexity without hurting external portability.
    -   *TUI safety*: Avoids thread-safety bugs in raw-TTY rendering and
        ensures deterministic cancellation across process groups.
-   **Alternatives considered**:
    -   *Long-lived bidirectional JSON-RPC daemon*: Adds daemon lifecycle and
        stale-socket recovery complexity for negligible startup savings.
    -   *Injecting prompts into an adjacent terminal pane via `tmux send-keys`*:
        Brittle when the target agent pane is mid-turn, in a permission prompt,
        or holding an unsent draft.

### Decision 4: Separate per-document Q&A persistence sidecar

-   **Choice**: Store Q&A threads in `~/.local/share/mdview/qa/<sha256>.json`
    (keyed by SHA-256 of the canonical document path), separate from
    `~/.local/share/mdview/reviews/<sha256>.json`.
-   **Rationale**: Guarantees by construction that review draft operations
    (feedback export, clearing comments, approving a document) cannot leak or
    accidentally wipe Q&A threads.

## Architecture

```mermaid
flowchart LR
  Config["config.toml\n(Keymap + AskSettings)"]
  TUI["mdview_tui\n(select loop + AskDrawer + FIFO Queue)"]
  Store["Q&A Thread Store\n(~/.local/share/mdview/qa)"]
  Review["Review Draft Store\n(~/.local/share/mdview/reviews)"]
  Backend["MDVIEW_ASK_CMD\n(External Subprocess)"]

  Config --> TUI
  TUI -->|"Thread-scoped JSON (stdin)"| Backend
  Backend -->|"NDJSON events (stdout)"| TUI
  TUI <-->|"Persist QaThreads"| Store
  TUI -->|"Promote via 'c'"| Review
```

-   **Sidecar JSON structure**: Each document's Q&A file stores a schema
    version, canonical path, and `threads` array, where each thread holds
    `thread_id`, `anchor_line`, timestamps, and an ordered `turns` array.
    Queued turns are held in memory and persisted once created; unfinished
    turns are marked `canceled` if the viewer exits early.
-   **Event loop integration**: The interactive TUI loop monitors the active
    backend subprocess's non-blocking `stdout` and `stderr` pipes alongside
    terminal input and resize wakeup descriptors, draining line-buffered NDJSON
    events into the controller and advancing the FIFO queue on process exit.
-   **Process-group cleanup**: Spawn the backend in its own process group so
    cancellation cleanly terminates both wrapper scripts and nested CLI
    subprocesses.

## Concept Model (AIS)

```ais
concept AskDrawerSession affords
  model:
    threads: list[QaThread]
    queue: list[QueuedTurn]
    review_comments: map[int, string]
    in_flight: bool
  submit_question :: self -> int -> string -> string -> ()
  receive_event :: self -> StreamEvent -> ()
  cancel_inflight :: self -> ()
  promote_to_comment :: self -> int -> ()
  clear_qa :: self -> ()
  export_review_feedback :: self -> ReviewExport
```

## Risks / Trade-offs

-   **Kitty image rows near the bottom separator when drawer opens** ->
    Viewport clipping truncates rendered document rows above the separator;
    verify clipped `U+10EEEE` placement rows do not bleed into the drawer
    region during implementation.
-   **Queued follow-up on the same thread before prior turn finishes** -> When
    dequeuing turn `k` of thread `T`, build its `history` snapshot at dequeue
    time (not enqueue time) so turn `k` receives turn `k-1`'s completed answer!
