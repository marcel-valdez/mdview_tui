<!--
sdd_spec_id: docs/openspec/specs/config/spec.md
sdd_implements: None
sdd_extends: None
sdd_uses: None
sdd_level: COMPONENT
sdd_cujspec_product: None
-->

# mdview TOML Configuration and Keybindings

**Implements Spec:** None

**Extends Spec:** None

## Overview

Users frequently customize terminal viewer keybindings and layout defaults to
align with their editor and multiplexer muscle memory. This specification
defines a TOML configuration contract for `mdview` that exposes every
interactive keybinding across all viewer modes, along with Q&A drawer settings,
while preserving zero-configuration defaults and fail-soft error handling.

## Requirements

### REQ-0001: Configuration file discovery and precedence {#req-0001}

*   **CUJ UUID:** None

`mdview` MUST resolve its TOML configuration file path using the following
precedence order:

1.  Explicit CLI flag `--config <path>` when provided.
2.  `MDVIEW_CONFIG` environment variable when set and non-empty.
3.  `$XDG_CONFIG_HOME/mdview/config.toml` when `XDG_CONFIG_HOME` is set and
    non-empty, otherwise `~/.config/mdview/config.toml`.

When no configuration file exists at the default path (precedence 3), `mdview`
MUST start cleanly using built-in defaults without creating a file or showing
an error. When an explicitly specified `--config <path>` or `MDVIEW_CONFIG`
path does not exist, `mdview` MUST fall back to built-in defaults and surface
a non-fatal warning notice.

A configuration file MAY specify a top-level `include` key (a single path
string or list of path strings, supporting `~` expansion and paths relative to
the including file's directory) to layer additional TOML override files on top
of the base configuration:

-   Each existing included file MUST be deep-merged in order over the base
    document so included keys override base keys (and later includes override
    earlier ones) while preserving non-overridden sibling keys within `[ask]`
    and `[keybindings.<mode>]`.
-   Missing included files MUST emit a non-fatal validation warning naming the
    missing path and continue loading the remaining configuration and other
    includes without failing fast, so a shared base config can be reused across
    different environments.
-   Include cycles MUST be detected and skipped with a non-fatal validation
    warning, and malformed TOML in an existing included file MUST emit a
    non-fatal warning without discarding valid settings from other files.

#### Scenario: Default startup without a config file

-   **WHEN** neither `--config` nor `MDVIEW_CONFIG` is set and
    `~/.config/mdview/config.toml` does not exist
-   **THEN** `mdview` starts with built-in defaults and displays no warning

#### Scenario: Included overlay TOML overrides base settings cleanly

-   **WHEN** `~/.config/mdview/config.toml` sets `[ask].compact_height_pct = 30`
    and `include = ["~/.local/overlay.toml", "~/.local/missing.toml"]`, and
    `overlay.toml` sets `[ask].command = "custom-ask"`
-   **THEN** `mdview` loads `command = "custom-ask"` while retaining
    `compact_height_pct = 30`, emits a non-fatal `missing_include` warning for
    `missing.toml`, and continues running without failing fast

### REQ-0002: Mode-scoped keybinding customization {#req-0002}

*   **CUJ UUID:** None

The configuration file MUST support a `[keybindings.<mode>]` table for every
interactive mode (`normal`, `comment`, `search`, `comments_drawer`,
`ask_drawer`, `ask_input`, and `help`), mapping semantic action names to either
a single key token string or a list of key token strings.

Key tokens MUST use a single canonical Emacs/tmux terminal key notation:

-   Single printable characters (`a`, `A`, `/`, `?`, `[`, `]`, `<`, `>`),
    case-sensitive.
-   Named terminal keys (`Enter`, `Esc`, `Tab`, `Space`, `Up`, `Down`, `Left`,
    `Right`, `PgUp`, `PgDn`, `Home`, `End`, `Backspace`, `Delete`).
-   Modifier chords using strictly `C-` (Control), `M-` (Meta/Alt), and `S-`
    (Shift) prefixes in canonical `C-M-S-` order (e.g., `C-g`, `M-v`, `C-M-z`,
    `S-Tab`, `C-S-g`, `M-<`). Shifted Control letter shorthand `C-G` MUST be
    normalized to `C-S-g` (or rejected if ambiguous—specifically, uppercase
    letter targets under `C-` or `M-` normalize to explicit `S-<lower>`).

Alternate modifier syntaxes (such as `Ctrl+g`, `Alt+v`, `Shift+Tab`, `Escape`)
and non-terminal modifiers (`Super`, `s-`, `Cmd`, `Win`, `Hyper`, `H-`) MUST be
rejected as invalid key tokens with a clear, actionable validation warning
pointing to the canonical Emacs/tmux syntax.

Unspecified actions MUST retain their built-in default bindings. Binding an
action to an empty list (`[]`) MUST unbind that action without error. When a
user binds a key token to action B in a mode where that key was previously
bound by default to action A, action B MUST take precedence and action A MUST
lose only that overridden key (retaining any other default keys it has).

```ais
contract KeymapResolver.resolve
  goal: "Merge valid user TOML keybindings over defaults without key collisions"
  requires:
    - valid_mode(mode)
  provides:
    - no_duplicate_keys_in_mode(result, mode)
    - valid_overrides_applied(result, user_overrides, mode)
```

#### Scenario: Rebinding Ctrl+G in ask_input overrides default cleanly

-   **WHEN** `[keybindings.ask_input]` sets `cancel = ["C-g", "Esc"]` and
    `external_editor = ["C-e"]`
-   **THEN** `C-g` cancels question input, `C-e` opens the external editor, and
    all other modes keep their default bindings

#### Scenario: Non-canonical or non-terminal key tokens are rejected safely

-   **WHEN** `[keybindings.normal]` sets `quit = ["Ctrl+q"]` or
    `ask = ["Super-a"]`
-   **THEN** `mdview --check-config` exits non-zero explaining the canonical
    Emacs/tmux format (`C-q`) and that `Super` is unsupported in terminals,
    while interactive `mdview` ignores the invalid entries and keeps defaults

### REQ-0003: Ask drawer and viewer defaults in TOML {#req-0003}

*   **CUJ UUID:** None

The configuration file MUST support an `[ask]` table with optional keys:

-   `command`: backend command string (overridden by `MDVIEW_ASK_CMD` when
    `MDVIEW_ASK_CMD` is set and non-empty).
-   `compact_height_pct`: integer percentage (15–50) for compact drawer height.
-   `expanded_height_pct`: integer percentage (40–85) for expanded drawer
    height; MUST satisfy `compact_height_pct <= expanded_height_pct` (otherwise
    both fall back to defaults with a validation warning).
-   `max_history_turns`: positive integer cap on prior thread turns sent to the
    backend.
-   `max_excerpt_lines`: positive integer cap on raw Markdown lines included in
    the question excerpt.

Environment variables MUST take precedence over corresponding TOML values when
both are set.

#### Scenario: Environment variable overrides TOML backend command

-   **WHEN** `[ask]` sets `command = "backend-a"` and `MDVIEW_ASK_CMD` is set
    to `"backend-b --flag"`
-   **THEN** `mdview` invokes `backend-b --flag`

### REQ-0004: Fail-soft validation and config inspection {#req-0004}

*   **CUJ UUID:** None

Malformed TOML syntax, unknown mode or action names, invalid key tokens,
out-of-range numeric settings, or conflicting duplicate user bindings of the
same key to two different actions within the same mode MUST NOT crash `mdview`.

On any validation error, `mdview` MUST ignore only the invalid entries (or the
entire file on a TOML syntax error), apply built-in defaults for affected
entries, and surface a concise non-fatal warning naming the config path and
offending key(s).

`mdview` MUST provide a `--check-config` CLI flag that validates the resolved
TOML configuration, prints all warnings or errors (including a warning if
`normal` mode leaves all quit actions unbound), and exits `0` when valid and
non-zero when invalid without entering interactive mode.

#### Scenario: Duplicate user binding surfaces warning without crashing

-   **WHEN** `[keybindings.normal]` binds `"a"` to both `ask` and `approve`
-   **THEN** `mdview --check-config` exits non-zero reporting the duplicate
    key `"a"` in `normal`, and interactive `mdview` starts using defaults for
    the conflicting entries with a status warning
