# mdview Keybindings & Configuration Reference

`mdview` reads optional TOML configuration from:

1. `--config <path>` (CLI flag, highest precedence)
2. `MDVIEW_CONFIG` environment variable
3. `$XDG_CONFIG_HOME/mdview/config.toml` (defaults to `~/.config/mdview/config.toml`)

Validate your config without entering interactive mode:

```bash
mdview --check-config
mdview --config /path/to/config.toml --check-config
```

## Canonical Key Notation (Emacs / tmux Terminal Keys)

`mdview` accepts **one** canonical Emacs/tmux key notation for terminal-deliverable
keys:

- **Modifiers** (must appear in strict `C-M-S-` order):
  - `C-` — Control (e.g. `C-g`, `C-n`, `C-p`, `C-c`)
  - `M-` — Meta / Alt (e.g. `M-v`, `M-<`, `M->`)
  - `S-` — Shift, used with named keys or modified letters (e.g. `S-Tab`, `C-S-g`)
  - Uppercase letters under `C-` or `M-` (such as `C-G`) normalize to `C-S-g`.
- **Standalone printable characters** are case-sensitive: `g` vs `G`, `a`, `A`,
  `/`, `?`, `[`, `]`, `{`, `}`, `<`, `>`.
- **Supported named terminal keys** (exact casing):
  `Enter`, `Esc`, `Tab`, `Space`, `Up`, `Down`, `Left`, `Right`, `PgUp`,
  `PgDn`, `Home`, `End`, `Backspace`, `Delete`.
- **Rejected syntax**:
  - Non-canonical aliases (`Ctrl+g`, `Alt+v`, `Shift+Tab`, `Escape`, `Return`)
    are rejected with a hint pointing to the canonical form.
  - Non-terminal OS modifiers (`Super`, `s-`, `Cmd`, `Win`, `Hyper`, `H-`) are
    rejected because terminals/SSH/tmux cannot reliably deliver them.

> **Terminal caveat for `C-S-<letter>`:** Legacy VT100 terminals send the same
> control byte for `C-g` and `C-S-g`. Distinguishing `C-S-<letter>` requires a
> terminal supporting CSI-u / Kitty keyboard protocol (such as Kitty or
> `tmux 3.8+` with `set -s extended-keys on`).

## Overriding & Unbinding Rules

- Every `[keybindings.<mode>]` entry accepts either a single string (`"a"`) or a
  list of strings (`["j", "Down", "C-n"]`).
- Unspecified actions keep their built-in defaults.
- Binding an action to `[]` unbinds it cleanly.
- Assigning a key to action B automatically removes that key from any default
  action A in the same mode (leaving A's remaining keys intact).
- Binding the same key to two different actions in the same mode triggers a
  validation warning and reverts the conflicting entries to defaults.

## Default Keybindings by Mode

### `[keybindings.normal]`

| Action ID | Default Keys | Description |
| :--- | :--- | :--- |
| `move_down` | `j`, `Down`, `C-n` | Move caret down one row |
| `move_up` | `k`, `Up`, `C-p` | Move caret up one row |
| `page_down` | `Space`, `PgDn`, `C-v`, `f` | Scroll down one page |
| `page_up` | `b`, `PgUp`, `M-v` | Scroll up one page |
| `half_down` | `d`, `C-d` | Scroll down half page |
| `half_up` | `u`, `C-u` | Scroll up half page |
| `top` | `g`, `Home`, `<`, `M-<` | Jump to top of document |
| `bottom` | `G`, `End`, `>`, `M->` | Jump to bottom of document |
| `comment` | `c`, `Enter` | Add or edit inline review comment |
| `external_editor` | `E`, `C-g` | Edit review comment in Emacs / `$EDITOR` |
| `delete_comment` | `x`, `D` | Delete comment on current line |
| `clear_comments` | `X` | Clear all review comments for document |
| `comments_drawer` | `C` | Open review comments drawer |
| `next_comment` | `Tab`, `]` | Jump to next review comment |
| `prev_comment` | `S-Tab`, `[` | Jump to previous review comment |
| `ask` | `a` | Ask a question anchored at current line |
| `toggle_ask_drawer` | `t` | Open Q&A drawer in browse mode |
| `search` | `/` | Start forward text search |
| `search_next` | `n` | Next search match |
| `search_prev` | `N` | Previous search match |
| `toggle_raw` | `r` | Toggle raw Markdown vs rendered view |
| `reload` | `R` | Reload document from disk |
| `zoom_in` | `+`, `=` | Increase diagram zoom |
| `zoom_out` | `-`, `_` | Decrease diagram zoom |
| `zoom_reset` | `0` | Reset diagram zoom to 100% |
| `help` | `?`, `h` | Toggle keyboard shortcuts overlay |
| `open_picker` | `o` | Switch files via `fzf` picker |
| `approve` | `A` | Approve document and copy feedback |
| `quit_export` | `q` | Quit and copy draft comments |
| `quit_no_export` | `Q` | Quit without copying comments |

### `[keybindings.ask_drawer]`

| Action ID | Default Keys | Description |
| :--- | :--- | :--- |
| `scroll_down` | `j`, `Down`, `C-n` | Scroll active thread / index down |
| `scroll_up` | `k`, `Up`, `C-p` | Scroll active thread / index up |
| `half_down` | `d` | Scroll half page down |
| `half_up` | `u` | Scroll half page up |
| `page_down` | `PgDn` | Scroll full page down |
| `page_up` | `PgUp` | Scroll full page up |
| `prev_thread` | `[` | Switch to previous Q&A thread |
| `next_thread` | `]` | Switch to next Q&A thread |
| `prev_turn` | `{` | Jump to previous turn in active thread |
| `next_turn` | `}` | Jump to next turn in active thread |
| `toggle_thread_index` | `L` | Toggle compact Thread Index list |
| `jump_to_anchor` | `Enter` | Close drawer and jump to thread line |
| `ask_followup` | `a` | Ask follow-up on active thread |
| `new_thread` | `N` | Start a fresh thread on current line |
| `promote_to_comment` | `c` | Jump to anchor line and open comment |
| `toggle_height` | `z` | Toggle compact vs expanded drawer height |
| `delete_entry` | `x` | Delete queued turn or selected thread |
| `clear_all` | `X` | Clear all Q&A threads (keeps comments) |
| `cancel_inflight` | `C-c` | Cancel active stream and advance queue |
| `close` | `Esc`, `t`, `q` | Close Q&A drawer (keeps streaming) |

### `[keybindings.ask_input]`

| Action ID | Default Keys | Description |
| :--- | :--- | :--- |
| `submit` | `Enter` | Submit question (`!` prefix = deep mode) |
| `external_editor` | `C-g` | Compose multi-line question in editor |
| `cancel` | `Esc` | Cancel question input |

### `[keybindings.comments_drawer]`

| Action ID | Default Keys | Description |
| :--- | :--- | :--- |
| `select_next` | `j`, `Down`, `C-n` | Select next comment |
| `select_prev` | `k`, `Up`, `C-p` | Select previous comment |
| `jump` | `Enter` | Jump to selected comment line |
| `edit` | `e`, `c` | Edit selected comment inline |
| `external_editor` | `E` | Edit selected comment in editor |
| `open_raw` | `r` | Jump to comment in raw Markdown view |
| `delete` | `x`, `D` | Delete selected comment |
| `close` | `Esc`, `C`, `q`, `C-g` | Close comments drawer |

### `[keybindings.comment]`, `[keybindings.search]`, `[keybindings.help]`

- `comment`: `submit` (`Enter`), `cancel` (`Esc`), `external_editor` (`C-g`)
- `search`: `submit` (`Enter`), `cancel` (`Esc`, `C-g`)
- `help`: `close` (`?`, `h`, `q`, `Esc`, `C-g`, `Enter`, `Space`)

## Including Override Config Files (`include`)

A base `config.toml` can layer one or more external override TOML files via a
top-level `include` string or list (supporting `~` expansion and paths relative
to the base file). Existing included files are deep-merged in order so they
override matching keys in the base config while preserving other keys. If an
included file does not exist, `mdview` emits a non-fatal warning and continues
loading the rest of the configuration so shared dotfiles remain reusable across
environments:

```toml
include = ["~/.googlerc.d/config/mdview/config.toml"]
```

## Example `~/.config/mdview/config.toml`

```toml
[ask]
command = "mdview-jetski-ask"
compact_height_pct = 35
expanded_height_pct = 65
max_history_turns = 12
max_excerpt_lines = 40

[keybindings.normal]
ask = ["a"]
toggle_ask_drawer = ["t"]
scroll_down = []  # unknown keys warn fail-soft without crashing

[keybindings.ask_input]
cancel = ["C-g", "Esc"]
external_editor = ["C-e"]
```
