"""TOML configuration discovery, schema defaults, and validation for mdview.

Loads `~/.config/mdview/config.toml` (with `--config` and `MDVIEW_CONFIG`
overrides), merges mode-scoped keybindings via `tui_keybindings.KeymapResolver`,
and validates `[ask]` drawer settings with fail-soft fallback to built-in
defaults.

Usage Example:
  cfg = load_config()
  rc, report = format_check_config_report(cfg)
"""

from __future__ import annotations

from collections.abc import Mapping
import dataclasses
import os
import tomllib
import types

import tui_keybindings

# Governing: docs/openspec/specs/config/spec.md#req-0001
CONFIG_ENV_VAR: str = "MDVIEW_CONFIG"
ASK_CMD_ENV_VAR: str = "MDVIEW_ASK_CMD"
DEFAULT_CONFIG_REL_PATH: str = "mdview/config.toml"

# Governing: docs/openspec/specs/config/spec.md#req-0003
DEFAULT_ASK_COMPACT_HEIGHT_PCT: int = 35
DEFAULT_ASK_EXPANDED_HEIGHT_PCT: int = 65
DEFAULT_ASK_MAX_HISTORY_TURNS: int = 12
DEFAULT_ASK_MAX_EXCERPT_LINES: int = 40

MIN_COMPACT_HEIGHT_PCT: int = 15
MAX_COMPACT_HEIGHT_PCT: int = 50
MIN_EXPANDED_HEIGHT_PCT: int = 40
MAX_EXPANDED_HEIGHT_PCT: int = 85

_ASK_KNOWN_SCALAR_KEYS: frozenset[str] = frozenset({
    "command",
    "compact_height_pct",
    "expanded_height_pct",
    "max_history_turns",
    "max_excerpt_lines",
})

_TOP_LEVEL_KNOWN_KEYS: frozenset[str] = frozenset(
    {"include", "keybindings", "ask"}
)

# Governing: docs/openspec/specs/config/spec.md#req-0002
# Governing: docs/openspec/specs/ask_drawer/spec.md#req-0002
DEFAULT_KEYBINDING_SCHEMA: Mapping[str, Mapping[str, tuple[str, ...]]] = (
    types.MappingProxyType({
        "normal": types.MappingProxyType({
            "move_down": ("j", "Down", "C-n"),
            "move_up": ("k", "Up", "C-p"),
            "page_down": ("Space", "PgDn", "C-v", "f"),
            "page_up": ("b", "PgUp", "M-v"),
            "half_down": ("d", "C-d"),
            "half_up": ("u", "C-u"),
            "top": ("g", "Home", "<", "M-<"),
            "bottom": ("G", "End", ">", "M->"),
            "comment": ("c", "Enter"),
            "external_editor": ("E", "C-g"),
            "delete_comment": ("x", "D"),
            "clear_comments": ("X",),
            "comments_drawer": ("C",),
            "next_comment": ("Tab", "]"),
            "prev_comment": ("S-Tab", "["),
            "ask": ("a",),
            "toggle_ask_drawer": ("t",),
            "search": ("/",),
            "search_next": ("n",),
            "search_prev": ("N",),
            "toggle_raw": ("r",),
            "reload": ("R",),
            "zoom_in": ("+", "="),
            "zoom_out": ("-", "_"),
            "zoom_reset": ("0",),
            "help": ("?", "h"),
            "open_picker": ("o",),
            "approve": ("A",),
            "quit_export": ("q",),
            "quit_no_export": ("Q",),
        }),
        "comment": types.MappingProxyType({
            "submit": ("Enter",),
            "cancel": ("Esc",),
            "external_editor": ("C-g",),
        }),
        "search": types.MappingProxyType({
            "submit": ("Enter",),
            "cancel": ("Esc", "C-g"),
        }),
        "comments_drawer": types.MappingProxyType({
            "select_next": ("j", "Down", "C-n"),
            "select_prev": ("k", "Up", "C-p"),
            "jump": ("Enter",),
            "edit": ("e", "c"),
            "external_editor": ("E",),
            "open_raw": ("r",),
            "delete": ("x", "D"),
            "close": ("Esc", "C", "q", "C-g"),
        }),
        "ask_drawer": types.MappingProxyType({
            "scroll_down": ("j", "Down", "C-n"),
            "scroll_up": ("k", "Up", "C-p"),
            "half_down": ("d",),
            "half_up": ("u",),
            "page_down": ("PgDn",),
            "page_up": ("PgUp",),
            "prev_thread": ("[",),
            "next_thread": ("]",),
            "prev_turn": ("{",),
            "next_turn": ("}",),
            "toggle_thread_index": ("L",),
            "jump_to_anchor": ("Enter",),
            "ask_followup": ("a",),
            "new_thread": ("N",),
            "promote_to_comment": ("c",),
            "toggle_height": ("z",),
            "delete_entry": ("x",),
            "clear_all": ("X",),
            "cancel_inflight": ("C-c",),
            "close": ("Esc", "t", "q"),
        }),
        "ask_input": types.MappingProxyType({
            "submit": ("Enter",),
            "external_editor": ("C-g",),
            "cancel": ("Esc",),
        }),
        "help": types.MappingProxyType({
            "close": ("?", "h", "q", "Esc", "C-g", "Enter", "Space"),
        }),
    })
)

_REQUIRED_ANY_ACTIONS: Mapping[str, tuple[str, ...]] = types.MappingProxyType({
    "normal": ("quit_export", "quit_no_export"),
})


# Governing: docs/openspec/specs/config/spec.md#req-0003
@dataclasses.dataclass(frozen=True)
class AskSettings:
  """Resolved `[ask]` configuration values for the Q&A drawer."""

  command: str | None = None
  compact_height_pct: int = DEFAULT_ASK_COMPACT_HEIGHT_PCT
  expanded_height_pct: int = DEFAULT_ASK_EXPANDED_HEIGHT_PCT
  max_history_turns: int = DEFAULT_ASK_MAX_HISTORY_TURNS
  max_excerpt_lines: int = DEFAULT_ASK_MAX_EXCERPT_LINES


# Governing: docs/openspec/specs/config/spec.md#req-0001
# Governing: docs/openspec/specs/config/spec.md#req-0004
@dataclasses.dataclass(frozen=True)
class MdviewConfig:
  """Complete resolved configuration for an `mdview` session."""

  config_path: str | None
  keymap: tui_keybindings.Keymap
  ask: AskSettings
  warnings: tuple[tui_keybindings.ValidationWarning, ...] = ()


# Governing: docs/openspec/specs/config/spec.md#req-0001
def resolve_config_path(
    cli_config: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[str, bool]:
  """Resolves the TOML config path using CLI > env > XDG > default precedence.

  Args:
    cli_config: Optional path passed via `--config`.
    environ: Optional environment mapping (defaults to `os.environ`).

  Returns:
    Tuple `(resolved_path, is_explicit)` where `is_explicit` is `True` when
    the path came from `--config` or `MDVIEW_CONFIG`.

  Usage Example:
    path, explicit = resolve_config_path(cli_config=None)
  """
  env = os.environ if environ is None else environ
  if cli_config is not None and cli_config.strip():
    return os.path.expanduser(cli_config.strip()), True
  env_cfg = env.get(CONFIG_ENV_VAR, "").strip()
  if env_cfg:
    return os.path.expanduser(env_cfg), True
  xdg_home = env.get("XDG_CONFIG_HOME", "").strip()
  if xdg_home:
    return os.path.join(os.path.expanduser(xdg_home), DEFAULT_CONFIG_REL_PATH), False
  return (
      os.path.join(os.path.expanduser("~"), ".config", DEFAULT_CONFIG_REL_PATH),
      False,
  )


# Governing: docs/openspec/specs/config/spec.md#req-0003
# Governing: docs/openspec/specs/config/spec.md#req-0004
def _parse_ask_settings(
    raw_ask: object,
    environ: Mapping[str, str],
    warnings: list[tui_keybindings.ValidationWarning],
) -> AskSettings:
  """Validates `[ask]` TOML settings and applies environment overrides."""
  command: str | None = None
  compact_pct = DEFAULT_ASK_COMPACT_HEIGHT_PCT
  expanded_pct = DEFAULT_ASK_EXPANDED_HEIGHT_PCT
  max_history = DEFAULT_ASK_MAX_HISTORY_TURNS
  max_excerpt = DEFAULT_ASK_MAX_EXCERPT_LINES

  if raw_ask is not None:
    if not isinstance(raw_ask, Mapping):
      warnings.append(
          tui_keybindings.ValidationWarning(
              code="invalid_ask_table",
              message="[ask] must be a TOML table.",
              section="ask",
          )
      )
    else:
      for key, val in raw_ask.items():
        # Allow backend-specific sub-tables (e.g. [ask.jetski]) as pass-through.
        if isinstance(val, Mapping) and key not in _ASK_KNOWN_SCALAR_KEYS:
          continue
        if key not in _ASK_KNOWN_SCALAR_KEYS:
          warnings.append(
              tui_keybindings.ValidationWarning(
                  code="unknown_ask_key",
                  message=f"Unknown key '{key}' in [ask].",
                  section="ask",
                  key=key,
              )
          )
          continue

        if key == "command":
          if isinstance(val, str):
            command = val.strip() or None
          else:
            warnings.append(
                tui_keybindings.ValidationWarning(
                    code="invalid_ask_value",
                    message="[ask].command must be a string.",
                    section="ask",
                    key="command",
                )
            )
        elif key == "compact_height_pct":
          if (
              isinstance(val, int)
              and not isinstance(val, bool)
              and MIN_COMPACT_HEIGHT_PCT <= val <= MAX_COMPACT_HEIGHT_PCT
          ):
            compact_pct = val
          else:
            warnings.append(
                tui_keybindings.ValidationWarning(
                    code="invalid_ask_value",
                    message=(
                        "[ask].compact_height_pct must be an integer between "
                        f"{MIN_COMPACT_HEIGHT_PCT} and "
                        f"{MAX_COMPACT_HEIGHT_PCT}."
                    ),
                    section="ask",
                    key="compact_height_pct",
                )
            )
        elif key == "expanded_height_pct":
          if (
              isinstance(val, int)
              and not isinstance(val, bool)
              and MIN_EXPANDED_HEIGHT_PCT <= val <= MAX_EXPANDED_HEIGHT_PCT
          ):
            expanded_pct = val
          else:
            warnings.append(
                tui_keybindings.ValidationWarning(
                    code="invalid_ask_value",
                    message=(
                        "[ask].expanded_height_pct must be an integer between "
                        f"{MIN_EXPANDED_HEIGHT_PCT} and "
                        f"{MAX_EXPANDED_HEIGHT_PCT}."
                    ),
                    section="ask",
                    key="expanded_height_pct",
                )
            )
        elif key == "max_history_turns":
          if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
            max_history = val
          else:
            warnings.append(
                tui_keybindings.ValidationWarning(
                    code="invalid_ask_value",
                    message="[ask].max_history_turns must be a positive integer.",
                    section="ask",
                    key="max_history_turns",
                )
            )
        elif key == "max_excerpt_lines":
          if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
            max_excerpt = val
          else:
            warnings.append(
                tui_keybindings.ValidationWarning(
                    code="invalid_ask_value",
                    message="[ask].max_excerpt_lines must be a positive integer.",
                    section="ask",
                    key="max_excerpt_lines",
                )
            )

  if compact_pct > expanded_pct:
    warnings.append(
        tui_keybindings.ValidationWarning(
            code="invalid_ask_height_order",
            message=(
                f"[ask].compact_height_pct ({compact_pct}) exceeds "
                f"[ask].expanded_height_pct ({expanded_pct}); reverting both "
                "to defaults."
            ),
            section="ask",
        )
    )
    compact_pct = DEFAULT_ASK_COMPACT_HEIGHT_PCT
    expanded_pct = DEFAULT_ASK_EXPANDED_HEIGHT_PCT

  # Environment variables take precedence over TOML values.
  env_cmd = environ.get(ASK_CMD_ENV_VAR, "").strip()
  if env_cmd:
    command = env_cmd

  return AskSettings(
      command=command,
      compact_height_pct=compact_pct,
      expanded_height_pct=expanded_pct,
      max_history_turns=max_history,
      max_excerpt_lines=max_excerpt,
  )


def _deep_merge_toml(
    base: dict[str, object], overlay: Mapping[str, object]
) -> dict[str, object]:
  """Deep-merges TOML table `overlay` over `base` without mutating inputs."""
  merged: dict[str, object] = dict(base)
  for key, val in overlay.items():
    prev = merged.get(key)
    if isinstance(prev, dict) and isinstance(val, Mapping):
      merged[key] = _deep_merge_toml(prev, val)
    else:
      merged[key] = val
  return merged


# Governing: docs/openspec/specs/config/spec.md#req-0001
# Governing: docs/openspec/specs/config/spec.md#req-0004
def _load_merged_toml_file(
    path: str,
    warnings: list[tui_keybindings.ValidationWarning],
    visited: set[str],
) -> dict[str, object] | None:
  """Loads `path` and recursively deep-merges any existing `include` overlays."""
  canonical = os.path.realpath(path)
  visited.add(canonical)
  try:
    with open(canonical, "rb") as f:
      raw_doc = tomllib.load(f)
  except (OSError, tomllib.TOMLDecodeError) as exc:
    warnings.append(
        tui_keybindings.ValidationWarning(
            code="toml_syntax_error",
            message=f"Failed to parse {path}: {exc} (using defaults).",
        )
    )
    return None

  merged: dict[str, object] = {
      k: v for k, v in raw_doc.items() if k != "include"
  }
  raw_inc = raw_doc.get("include")
  if raw_inc is None:
    return merged

  inc_paths: list[str] = []
  if isinstance(raw_inc, str):
    if raw_inc.strip():
      inc_paths.append(raw_inc.strip())
  elif isinstance(raw_inc, list):
    for item in raw_inc:
      if isinstance(item, str) and item.strip():
        inc_paths.append(item.strip())
      else:
        warnings.append(
            tui_keybindings.ValidationWarning(
                code="invalid_include",
                message=f"Non-string or empty include entry {item!r} in {path}.",
                key="include",
            )
        )
  else:
    warnings.append(
        tui_keybindings.ValidationWarning(
            code="invalid_include",
            message=f"'include' in {path} must be a path string or list of paths.",
            key="include",
        )
    )
    return merged

  base_dir = os.path.dirname(canonical)
  for raw_target in inc_paths:
    expanded = os.path.expanduser(raw_target)
    if not os.path.isabs(expanded):
      expanded = os.path.join(base_dir, expanded)
    if not os.path.isfile(expanded):
      warnings.append(
          tui_keybindings.ValidationWarning(
              code="missing_include",
              message=f"Included config file not found: {expanded} (skipping).",
              key="include",
          )
      )
      continue
    inc_canonical = os.path.realpath(expanded)
    if inc_canonical in visited:
      warnings.append(
          tui_keybindings.ValidationWarning(
              code="include_cycle",
              message=f"Skipping cyclic config include: {expanded}.",
              key="include",
          )
      )
      continue
    overlay_doc = _load_merged_toml_file(expanded, warnings, visited)
    if overlay_doc is not None:
      merged = _deep_merge_toml(merged, overlay_doc)

  return merged


# Governing: docs/openspec/specs/config/spec.md#req-0001
# Governing: docs/openspec/specs/config/spec.md#req-0004
def load_config(
    cli_config: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> MdviewConfig:
  """Loads and validates `mdview`'s TOML config with fail-soft defaults.

  Args:
    cli_config: Optional path passed via `--config`.
    environ: Optional environment mapping (defaults to `os.environ`).

  Returns:
    Resolved `MdviewConfig` including any non-fatal validation warnings.

  Usage Example:
    cfg = load_config(cli_config="/tmp/config.toml")
  """
  env = os.environ if environ is None else environ
  resolver = tui_keybindings.KeymapResolver(
      DEFAULT_KEYBINDING_SCHEMA,
      required_any_actions=_REQUIRED_ANY_ACTIONS,
  )
  config_path, is_explicit = resolve_config_path(
      cli_config=cli_config, environ=env
  )
  warnings: list[tui_keybindings.ValidationWarning] = []

  if not os.path.isfile(config_path):
    if is_explicit:
      warnings.append(
          tui_keybindings.ValidationWarning(
              code="missing_explicit_config",
              message=f"Config file not found: {config_path} (using defaults).",
          )
      )
    keymap, km_warnings = resolver.resolve(None)
    warnings.extend(km_warnings)
    ask = _parse_ask_settings(None, env, warnings)
    return MdviewConfig(
        config_path=config_path if is_explicit else None,
        keymap=keymap,
        ask=ask,
        warnings=tuple(warnings),
    )

  raw_doc = _load_merged_toml_file(config_path, warnings, set())
  if raw_doc is None:
    keymap, km_warnings = resolver.resolve(None)
    warnings.extend(km_warnings)
    ask = _parse_ask_settings(None, env, warnings)
    return MdviewConfig(
        config_path=config_path,
        keymap=keymap,
        ask=ask,
        warnings=tuple(warnings),
    )

  for top_key in raw_doc:
    if top_key not in _TOP_LEVEL_KNOWN_KEYS:
      warnings.append(
          tui_keybindings.ValidationWarning(
              code="unknown_top_level_key",
              message=f"Unknown top-level section '{top_key}' in {config_path}.",
              key=top_key,
          )
      )

  keymap, km_warnings = resolver.resolve(raw_doc.get("keybindings"))
  warnings.extend(km_warnings)
  ask = _parse_ask_settings(raw_doc.get("ask"), env, warnings)
  return MdviewConfig(
      config_path=config_path,
      keymap=keymap,
      ask=ask,
      warnings=tuple(warnings),
  )


# Governing: docs/openspec/specs/config/spec.md#req-0004
def format_check_config_report(cfg: MdviewConfig) -> tuple[int, str]:
  """Formats the human-readable output and exit code for `--check-config`.

  Args:
    cfg: Loaded `MdviewConfig`.

  Returns:
    Tuple `(exit_code, report_text)` (`0` when no warnings, `1` otherwise).

  Usage Example:
    rc, text = format_check_config_report(load_config())
  """
  source_label = cfg.config_path or "(built-in defaults; no config file found)"
  if not cfg.warnings:
    return 0, f"mdview config OK: {source_label}\n"
  lines = [f"mdview config validation failed ({source_label}):"]
  for warn in cfg.warnings:
    lines.append(f"  - [{warn.code}] {warn.message}")
  return 1, "\n".join(lines) + "\n"
