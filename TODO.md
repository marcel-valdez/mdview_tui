# Future Enhancements & Backlog

1. **Deferred: Inline GTD Task Token Hover & Jump (`SPEC-0002` / `ADR-0003`)**
   - Currently `mdview_tui` pre-renders documents once via `mdcat --ansi` with a
     1D row-only `SourceMap` (`scripts/mdview_source_map.py`) and delegates
     editing/jumping to Emacs via `Ctrl+G` / `E`.
   - Deferred from `SPEC-0002` in favor of Emacs `gtd-md-nav.el` (`eldoc` +
     `xref` / `helm-xref` backed by `.gtd/task_index.json`).
   - Revisit only if column-level token hit-testing is added to `mdview_tui`;
     can reuse `gtd_task_index.py lookup --json` without duplicating Org
     parsing.
