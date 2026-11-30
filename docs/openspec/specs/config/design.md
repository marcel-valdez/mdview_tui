<!--
sdd_spec_id: docs/openspec/specs/config/spec.md
sdd_implements: None
sdd_extends: None
sdd_uses: None
sdd_level: COMPONENT
-->

# Design: mdview TOML Configuration and Keybindings

## Context

[spec.md](spec.md) defines a TOML configuration layer for `mdview` covering
mode-scoped keybindings and Q&A drawer settings.

`mdview_tui` currently hardcodes all keyboard shortcuts directly inside its
interactive controller and help overlay. As the viewer adds the Q&A drawer and
users tune ergonomics across Emacs, `less`, and `tmux` muscle memory, editing
source code per key tweak creates unnecessary friction.

## Goals / Non-Goals

### Goals

-   Make every interactive keybinding in every viewer mode configurable from a
    single human-readable TOML file using one strict Emacs/tmux terminal key
    notation (`C-`, `M-`, `S-`).
-   Isolate the keybinding parser, validator, raw-TTY keystroke decoder, and
    action-event dispatcher into a self-contained, zero-dependency module
    (`scripts/tui_keybindings.py`) with no `mdview`-specific imports so it can
    be extracted into a shared library for future TUIs.
-   Keep `mdview_tui` 100% Python standard-library-only using `tomllib`
    (Python 3.11+).
-   Auto-generate the help overlay (`?` / `h`) and status-bar hints from the
    resolved active keymap, and ship a dedicated user-facing keybindings
    reference (`docs/KEYBINDINGS.md`) linked from `README.md`.

### Non-Goals

-   Supporting multiple competing key notation dialects (`Ctrl+G`, `Alt+v`,
    `Shift+Tab`) or non-terminal OS modifiers (`Super`, `Cmd`, `Hyper`).
-   Hot-reloading `config.toml` automatically via filesystem watchers (users
    can restart or re-open, or reload explicitly if added later).
-   Supporting arbitrary macro scripting or shell command bindings in v1.

## Decisions

### Decision 1: Reusable, TUI-agnostic keybinding library boundary

-   **Choice**: Factor all keybinding parsing, validation, terminal keystroke
    decoding, and action-event dispatching into a standalone, stdlib-only
    module (`scripts/tui_keybindings.py`) with zero `mdview` imports, structured
    into three decoupled layers:
    1.  **Parser & Schema Validator (`KeyChord`, `parse_key_spec`,
        `KeymapResolver`)**: Parses strict Emacs/tmux key notation from TOML
        tables (`tomllib`), validates against a host-supplied schema of
        `(mode -> action_id -> default_keys)`, resolves overrides without
        collisions (stripping overridden keys from previous default actions),
        and compiles an immutable `Keymap`.
    2.  **Raw-TTY Keystroke Decoder (`TerminalKeyDecoder`)**: Decodes raw
        `/dev/tty` bytes (UTF-8, control bytes, legacy `ESC` chords, CSI-u
        sequences, and SGR mouse events) directly into canonical `KeyChord`
        (or `MouseEvent`) values—the exact same type produced by
        `parse_key_spec`.
    3.  **Action Handler / Dispatcher (`KeyActionDispatcher`)**: Takes an
        active `mode` and decoded `KeyChord`, resolves it via `Keymap` into a
        typed `ActionEvent(mode, action_id, chord)`, and invokes registered
        host callbacks (or emits unmatched printable characters to text-input
        handlers).
-   **Host integration (`mdview_tui`)**: `mdview_tui` stays strictly
    domain-focused. It defines its `mdview` mode/action catalog, loads user
    overrides via `KeymapResolver`, registers domain callbacks for each
    `action_id` on `KeyActionDispatcher`, and never parses key strings or raw
    escape sequences itself.
-   **Reusability across raw-TTY and Textual TUIs**: `mdview_tui` is a
    stdlib-only raw-TTY TUI (not Textual), so it uses all three layers. Future
    Textual TUIs (such as `jetski_sidebar` or `tmux-notify`) already get raw
    keypress decoding from Textual, but can still reuse Layer 1 (`KeyChord`,
    `parse_key_spec`, `KeymapResolver`) behind a thin adapter that translates
    canonical `KeyChord` values into Textual key strings (including legacy
    `ESC+digit` workarounds) while sharing identical TOML config syntax and
    validation across all your TUIs.
-   **Alternatives considered**:
    -   *Inline keybinding parsing inside `mdview_tui.py`*: Faster initially,
        but couples TOML parsing, escape-sequence decoding, and `mdview`
        controller branches, forcing rewrites for every future TUI.
    -   *JSON configuration file*: Lacks comments, which makes iterating on
        commented-out keybinding experiments clunky.
    -   *Adopting Textual inside `mdview_tui`*: Breaks the zero-dependency
        stdlib constraint and conflicts with `mdview_tui`'s custom synchronized
        Kitty `U+10EEEE` virtual-placement renderer.

### Decision 2: Single canonical Emacs/tmux terminal-only key notation

-   **Choice**: Accept **only** one canonical Emacs/tmux notation for terminal
    keys:
    -   Modifiers: `C-` (Control), `M-` (Meta/Alt), `S-` (Shift) in strict
        `C-M-S-` order (e.g., `C-g`, `M-v`, `C-M-z`, `S-Tab`, `C-S-g`).
        Uppercase modified letters like `C-G` normalize to `C-S-g`.
    -   Standalone printable characters are case-sensitive (`g` vs `G`, `?`,
        `/`, `[`, `]`, `<`, `>`).
    -   Named keys: `Enter`, `Esc`, `Tab`, `Space`, `Up`, `Down`, `Left`,
        `Right`, `PgUp`, `PgDn`, `Home`, `End`, `Backspace`, `Delete`.
    -   Explicitly reject non-terminal modifiers (`Super`, `s-`, `Cmd`, `Win`,
        `Hyper`, `H-`) and non-canonical aliases (`Ctrl+g`, `Alt+v`,
        `Shift+Tab`, `Escape`) with targeted validation hints.
-   **Rationale**: Eliminates syntax ambiguity, keeps `config.toml` consistent
    with Emacs and `tmux` conventions, avoids promising OS-intercepted keys
    (`Super`) that terminals/SSH/tmux cannot reliably deliver, and simplifies
    both the parser and user mental model.

### Decision 3: Dynamic help overlay & dedicated user keybindings README

-   **Choice**: Render the in-viewer help overlay (`?` / `h`) and status-bar
    hints dynamically from the resolved `Keymap`, and provide a standalone
    user-facing keybinding reference (`docs/KEYBINDINGS.md`, linked from
    `README.md`) documenting every modifier meaning (`C-`, `M-`, `S-`),
    supported named key, terminal caveat (e.g., CSI-u for `C-S-<letter>`),
    viewer mode, action ID, and default binding.
-   **Rationale**: Guarantees that `?` always reflects live overrides while
    giving users a clear, copy-pasteable offline reference for editing
    `config.toml`.

## Architecture

```mermaid
flowchart LR
  subgraph Lib["Reusable Library (scripts/tui_keybindings.py — zero mdview imports)"]
    Parser["KeySpec Parser & Validator\n(Emacs/tmux C-/M-/S- only)"]
    Resolver["KeymapResolver\n(tomllib + schema merge)"]
    Decoder["TerminalKeyDecoder\n(raw /dev/tty -> KeyChord)"]
    Dispatch["KeyActionDispatcher\n((mode, KeyChord) -> ActionEvent)"]
  end

  subgraph Host["mdview_tui (Domain Logic Only)"]
    Schema["mdview Mode/Action Schema\n+ AskSettings"]
    Handlers["mdview Action Handlers\n(scroll, ask, comment, approve)"]
    Help["Dynamic Help Overlay\n& Status Hints"]
  end

  Toml["config.toml\n(~/.config/mdview/config.toml)"] --> Resolver
  Schema --> Resolver
  Parser --> Resolver
  Resolver -->|"Compiled Keymap + Warnings"| Dispatch
  Resolver -->|"Active Bindings"| Help
  Decoder -->|"KeyChord / MouseEvent"| Dispatch
  Dispatch -->|"ActionEvent(mode, action_id)"| Handlers
```

-   **Example user configuration**:

    ```toml
    [ask]
    compact_height_pct = 35
    expanded_height_pct = 65

    [keybindings.normal]
    ask = ["a"]
    toggle_ask_drawer = ["t"]
    scroll_down = ["j", "Down", "C-n"]
    scroll_up_page = ["M-v", "PgUp"]

    [keybindings.ask_input]
    external_editor = ["C-g"]
    cancel = ["Esc"]
    ```

-   **Overlay composition (`include`)**: A base `config.toml` may list optional
    external overlay files via top-level `include = [...]` (supporting `~` and
    relative paths). Existing files are recursively deep-merged over the base
    table in order (later includes win); missing included files emit a
    non-fatal `missing_include` warning and loading continues so shared base
    configs work across environments without failing fast.
-   **Python version floor**: Requires Python 3.11+ for stdlib `tomllib`
    (already satisfied on Cloudtop Python 3.13 and modern macOS Homebrew
    Python).

## Concept Model (AIS)

```ais
concept KeymapResolver affords
  model:
    schema: map[string, map[string, list[KeyChord]]]
  resolve :: self -> TomlMapping -> (Keymap, list[ValidationWarning])

concept KeyActionDispatcher affords
  model:
    keymap: Keymap
    handlers: map[string, ActionHandler]
  dispatch :: self -> string -> KeyChord -> option[ActionEvent]
```

## Risks / Trade-offs

-   **Users writing non-canonical or non-terminal keys (`Ctrl+G`, `Super-a`)**
    -> Reject strictly in `parse_key_spec` (fail-soft to defaults) and emit a
    targeted hint in `--check-config` and startup warnings (e.g., `"Use 'C-g'
    instead of 'Ctrl+G'; see docs/KEYBINDINGS.md"`).
-   **`C-S-<letter>` discrimination on legacy VT100 terminals** -> Legacy
    terminals emit the same control byte for `C-g` and `C-S-g`; full
    `C-S-<letter>` distinction works under CSI-u / Kitty keyboard protocol
    (Kitty and `tmux 3.8+` `extended-keys`). Document this explicitly in
    `docs/KEYBINDINGS.md`.
-   **User accidentally unbinding quit actions** -> Allow explicit `[]` for
    flexibility, and emit a clear `--check-config` warning when `normal` mode
    has no quit binding left.
