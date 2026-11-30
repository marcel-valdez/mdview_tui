# mdview_tui

Terminal Markdown and Mermaid diagram viewer with HiDPI Kitty graphics support,
width-bounded Unicode diagram fallback (for `mosh` / non-Kitty terminals), and
a line-anchored review commenter.

## Features

- **Rich Markdown & Table Rendering**: Uses `mdcat` (Dracula theme) with
  ANSI/OSC-8 aware line wrapping so prose, alerts, code blocks, and GFM tables
  fit cleanly inside any terminal width.
- **HiDPI Kitty Mermaid Graphics**: Batch-renders fenced `mermaid` blocks via
  Playwright + Mermaid into SHA-256 cached 2x Dracula PNGs
  (`~/.cache/mdview/`), transmitted as spec-compliant `<= 4096`-byte Kitty
  virtual placements (`U=1` + `U+10EEEE`) that scroll smoothly inside a
  synchronized-output (`?2026h`) raw-TTY viewer.
- **Full-Width Diagram Scaling & Zoom**: Automatically expands wide diagrams
  to the full terminal width (independent of prose's 120-column cap), rescales
  on Kitty font zoom (`SIGWINCH`), and supports `+` / `-` / `0` diagram zoom.
- **Auto-Detected `mosh` / Unicode Fallback**: Detects `mosh-server` or
  non-Kitty terminals and renders quote-aware, width-bounded Dracula Unicode
  box diagrams (auto-transposing wide `LR` flowcharts to `TD` when needed).
- **Line-Anchored Review Commenter**: Maps every rendered row back to its
  1-based raw source line (`L<N>`), persists draft comments across sessions in
  `~/.local/share/mdview/reviews/`, pops out to `emacs-client.sh` / Emacs
  (`Ctrl+G` / `E`) for multi-line notes, shows span badges for raw-mode diagram
  comments, and exports `[file.md]\nL<N>: ...` / `[Approved] file.md` via
  OSC-52 clipboard.
- **Smart `fzf` Picker (`--pick`) & Queue (`--queue`)**: Ranks active drafts,
  clipboard `.md` paths, active session artifacts (auto-filtering with
  `--query`), and workspace/notes docs with word-wrapped full paths (`--wrap=word`)
  and `Ctrl+/` preview toggle.

## Quick Start

```bash
# View a Markdown file interactively
./bin/mdview path/to/document.md

# Open the smart fzf picker (or consume a queued --queue file)
./bin/mdview --pick

# Stage a file for instant one-shot open (60s TTL)
./bin/mdview --queue path/to/document.md

# Non-interactive rendering to stdout
./bin/mdview --no-tui --diagrams=unicode -w 100 path/to/document.md
```

Press `?` or `h` inside the viewer for the live keyboard shortcut reference, or
see [docs/KEYBINDINGS.md](docs/KEYBINDINGS.md) for TOML configuration and
keybinding notation (`mdview --check-config`).

## Dependencies

- Python `3.11+` (standard library only, including `tomllib`)
- `mdcat` (`--ansi --theme=dracula`) for Markdown typography
- `kitten` (`icat --unicode-placeholder`) + Kitty `>= 0.28.0` for HiDPI diagrams
- Node.js + `playwright-core` + `mermaid` + Chrome/Chromium for PNG rendering
  (optional; falls back cleanly to Unicode box diagrams if absent)
- `fzf` (`>= 0.54` recommended for `--wrap=word`) for `--pick`

## Running Tests

```bash
python3 -P -m unittest discover -v -s tests -p 'test_mdview_*.py'
```
