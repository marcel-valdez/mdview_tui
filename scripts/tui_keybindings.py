"""Reusable, TUI-agnostic keybinding parser, decoder, and action dispatcher.

Provides three decoupled layers with zero application-specific imports:
1. Parser & Schema Validator (`KeyChord`, `parse_key_spec`, `KeymapResolver`)
   supporting one strict Emacs/tmux terminal key notation (`C-`, `M-`, `S-`).
2. Raw-TTY Keystroke Decoder (`TerminalKeyDecoder`) decoding raw `/dev/tty`
   bytes (UTF-8, control bytes, legacy `ESC` chords, CSI-u, SGR mouse) into
   canonical `KeyChord` or `MouseEvent` values.
3. Action Handler / Dispatcher (`KeyActionDispatcher`) mapping `(mode, chord)`
   pairs into typed `ActionEvent` dispatches for host callbacks.

Usage Example:
  schema = {"normal": {"quit": ("q", "C-c"), "down": ("j", "Down")}}
  resolver = KeymapResolver(schema)
  keymap, warnings = resolver.resolve({"normal": {"quit": ["C-q"]}})
  dispatcher = KeyActionDispatcher(keymap)
  event = dispatcher.resolve_action("normal", parse_key_spec("C-q"))
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
import dataclasses
import os
import re
import select

# Governing: docs/openspec/specs/config/spec.md#req-0002
NAMED_TERMINAL_KEYS: frozenset[str] = frozenset({
    "Enter",
    "Esc",
    "Tab",
    "Space",
    "Up",
    "Down",
    "Left",
    "Right",
    "PgUp",
    "PgDn",
    "Home",
    "End",
    "Backspace",
    "Delete",
})

_NAMED_KEYS_LOWER_MAP: Mapping[str, str] = {
    name.lower(): name for name in NAMED_TERMINAL_KEYS
}

_FORBIDDEN_ALIAS_HINTS: Mapping[str, str] = {
    "escape": "Use 'Esc' instead of 'Escape'.",
    "return": "Use 'Enter' instead of 'Return'.",
    "ret": "Use 'Enter' instead of 'RET'.",
    "cr": "Use 'Enter' instead of 'CR'.",
    "bs": "Use 'Backspace' instead of 'BS'.",
    "del": "Use 'Delete' instead of 'Del'.",
    "spc": "Use 'Space' instead of 'SPC'.",
    "pageup": "Use 'PgUp' instead of 'PageUp'.",
    "pagedown": "Use 'PgDn' instead of 'PageDown'.",
}

_FORBIDDEN_MODIFIER_PREFIXES: tuple[tuple[str, str], ...] = (
    ("ctrl+", "Use Emacs/tmux 'C-' notation instead of 'Ctrl+' (e.g., 'C-g')."),
    ("control+", "Use Emacs/tmux 'C-' notation instead of 'Control+'."),
    ("ctrl-", "Use 'C-' instead of 'Ctrl-' (e.g., 'C-g')."),
    ("alt+", "Use Emacs/tmux 'M-' notation instead of 'Alt+' (e.g., 'M-v')."),
    ("alt-", "Use 'M-' instead of 'Alt-' (e.g., 'M-v')."),
    ("meta+", "Use Emacs/tmux 'M-' notation instead of 'Meta+'."),
    ("meta-", "Use 'M-' instead of 'Meta-'."),
    ("shift+", "Use Emacs/tmux 'S-' notation instead of 'Shift+' (e.g., 'S-Tab')."),
    ("shift-", "Use 'S-' instead of 'Shift-' (e.g., 'S-Tab')."),
    ("super+", "Non-terminal 'Super' modifier is not supported in terminals."),
    ("super-", "Non-terminal 'Super' modifier is not supported in terminals."),
    ("cmd+", "Non-terminal 'Cmd' modifier is not supported in terminals."),
    ("cmd-", "Non-terminal 'Cmd' modifier is not supported in terminals."),
    ("win+", "Non-terminal 'Win' modifier is not supported in terminals."),
    ("win-", "Non-terminal 'Win' modifier is not supported in terminals."),
    ("hyper+", "Non-terminal 'Hyper' modifier is not supported in terminals."),
    ("hyper-", "Non-terminal 'Hyper' modifier is not supported in terminals."),
)

_SGR_MOUSE_RE = re.compile(r"^\x1b\[<(\d+);(\d+);(\d+)([Mm])$")
_CSI_U_RE = re.compile(r"^\x1b\[(\d+)(?:;(\d+))?u$")
_CSI_MOD_ARROW_RE = re.compile(r"^\x1b\[1;(\d+)([ABCDHF])$")
_CSI_MOD_TILDE_RE = re.compile(r"^\x1b\[(\d+);(\d+)~$")


class KeySpecError(ValueError):
  """Raised when a keybinding token violates canonical Emacs/tmux notation."""


# Governing: docs/openspec/specs/config/spec.md#req-0002
@dataclasses.dataclass(frozen=True)
class KeyChord:
  """Canonical representation of a terminal keystroke or binding.

  Attributes:
    key: Base key token (single printable character or named terminal key).
    ctrl: Whether Control (`C-`) modifier is active.
    meta: Whether Meta/Alt (`M-`) modifier is active.
    shift: Whether explicit Shift (`S-`) modifier is active (for named keys or
      modified letters like `C-S-g`; standalone shifted printable characters
      like `G` or `?` store the uppercase/symbol directly in `key`).
  """

  key: str
  ctrl: bool = False
  meta: bool = False
  shift: bool = False

  def canonical(self) -> str:
    """Formats this chord in strict `C-M-S-<key>` Emacs/tmux notation.

    Returns:
      Canonical string representation (e.g., `"C-g"`, `"C-S-g"`, `"S-Tab"`).

    Usage Example:
      KeyChord(key="g", ctrl=True).canonical()  # "C-g"
    """
    prefix = ""
    if self.ctrl:
      prefix += "C-"
    if self.meta:
      prefix += "M-"
    if self.shift:
      prefix += "S-"
    return f"{prefix}{self.key}"


@dataclasses.dataclass(frozen=True)
class MouseEvent:
  """Decoded SGR mouse event from `/dev/tty`."""

  button: int
  col: int
  row: int
  kind: str


# Governing: docs/openspec/specs/config/spec.md#req-0002
@dataclasses.dataclass(frozen=True)
class ActionEvent:
  """Typed action dispatched when a `KeyChord` matches an active mode binding.

  Attributes:
    mode: Active viewer mode name (e.g., `"normal"`, `"ask_drawer"`).
    action_id: Semantic action identifier configured in the schema.
    chord: Canonical `KeyChord` that triggered this action.
  """

  mode: str
  action_id: str
  chord: KeyChord


# Governing: docs/openspec/specs/config/spec.md#req-0004
@dataclasses.dataclass(frozen=True)
class ValidationWarning:
  """Non-fatal configuration or keybinding validation warning."""

  code: str
  message: str
  section: str = ""
  key: str = ""


# Governing: docs/openspec/specs/config/spec.md#req-0002
def parse_key_spec(spec: str) -> KeyChord:
  """Parses a single key specification in strict Emacs/tmux terminal notation.

  Accepts:
    - Single printable characters (`a`, `A`, `/`, `?`, `[`, `]`, `<`, `>`).
    - Named terminal keys (`Enter`, `Esc`, `Tab`, `Space`, `Up`, `Down`,
      `Left`, `Right`, `PgUp`, `PgDn`, `Home`, `End`, `Backspace`, `Delete`).
    - Modifier chords using `C-`, `M-`, and `S-` in strict `C-M-S-` order.
      Uppercase letter targets under `C-` or `M-` (e.g., `C-G`) normalize to
      explicit `S-<lower>` (`C-S-g`).

  Rejects non-canonical aliases (`Ctrl+g`, `Alt+v`, `Shift+Tab`, `Escape`) and
  non-terminal modifiers (`Super`, `s-`, `Cmd`, `Win`, `Hyper`, `H-`).

  Args:
    spec: Raw key specification string from configuration or schema.

  Returns:
    Canonical `KeyChord`.

  Raises:
    KeySpecError: If `spec` is empty, malformed, uses forbidden syntax, or
      contains unsupported modifiers.

  Usage Example:
    chord = parse_key_spec("C-G")  # KeyChord(key="g", ctrl=True, shift=True)
  """
  if not isinstance(spec, str) or not spec:
    raise KeySpecError("Key specification must be a non-empty string.")
  if spec != spec.strip():
    raise KeySpecError(
        f"Invalid key {spec!r}: leading or trailing whitespace is not allowed; "
        "use 'Space' for the space bar."
    )

  lower = spec.lower()
  if lower in _FORBIDDEN_ALIAS_HINTS:
    raise KeySpecError(f"Invalid key {spec!r}: {_FORBIDDEN_ALIAS_HINTS[lower]}")
  for bad_prefix, hint in _FORBIDDEN_MODIFIER_PREFIXES:
    if lower.startswith(bad_prefix):
      raise KeySpecError(f"Invalid key {spec!r}: {hint}")
  if "+" in spec and len(spec) > 1 and not spec.endswith("-+"):
    raise KeySpecError(
        f"Invalid key {spec!r}: use Emacs/tmux 'C-'/'M-'/'S-' prefixes instead "
        "of '+' syntax (e.g., 'C-g', 'M-v', 'S-Tab')."
    )

  # Parse strict C-M-S- prefix chain.
  ctrl = False
  meta = False
  shift = False
  rest = spec
  last_order = -1
  mod_order = {"C": 0, "M": 1, "S": 2}

  while len(rest) >= 3 and rest[1] == "-":
    prefix_ch = rest[0]
    if prefix_ch in ("s", "H"):
      raise KeySpecError(
          f"Invalid key {spec!r}: non-terminal modifier '{prefix_ch}-' "
          "(Super/Hyper) is not supported in terminals."
      )
    if prefix_ch not in mod_order:
      # Could be a single-char prefix typo like 'c-g' or 'm-v'.
      if prefix_ch.upper() in mod_order:
        raise KeySpecError(
            f"Invalid key {spec!r}: modifier prefix must be uppercase "
            f"'{prefix_ch.upper()}-' (e.g., '{prefix_ch.upper()}-{rest[2:]}')."
        )
      raise KeySpecError(
          f"Invalid key {spec!r}: unrecognized modifier prefix '{prefix_ch}-'. "
          "Supported modifiers are C-, M-, and S-."
      )
    order = mod_order[prefix_ch]
    if order == last_order:
      raise KeySpecError(
          f"Invalid key {spec!r}: duplicate modifier '{prefix_ch}-'."
      )
    if order < last_order:
      raise KeySpecError(
          f"Invalid key {spec!r}: modifiers must appear in canonical C-M-S- "
          "order."
      )
    last_order = order
    if prefix_ch == "C":
      ctrl = True
    elif prefix_ch == "M":
      meta = True
    elif prefix_ch == "S":
      shift = True
    rest = rest[2:]

  # Reject remaining forbidden prefixes inside the remainder (e.g., C-Alt+x).
  rest_lower = rest.lower()
  if rest_lower in _FORBIDDEN_ALIAS_HINTS:
    raise KeySpecError(
        f"Invalid key {spec!r}: {_FORBIDDEN_ALIAS_HINTS[rest_lower]}"
    )
  for bad_prefix, hint in _FORBIDDEN_MODIFIER_PREFIXES:
    if rest_lower.startswith(bad_prefix):
      raise KeySpecError(f"Invalid key {spec!r}: {hint}")

  # Check named terminal keys (exact canonical spelling required).
  if rest in NAMED_TERMINAL_KEYS:
    return KeyChord(key=rest, ctrl=ctrl, meta=meta, shift=shift)
  if rest_lower in _NAMED_KEYS_LOWER_MAP:
    canonical_name = _NAMED_KEYS_LOWER_MAP[rest_lower]
    raise KeySpecError(
        f"Invalid key {spec!r}: use canonical casing '{canonical_name}'."
    )

  # Single printable character target.
  if len(rest) == 1 and rest.isprintable():
    if rest == " ":
      raise KeySpecError(
          f"Invalid key {spec!r}: use 'Space' instead of a literal space."
      )
    if (ctrl or meta) and rest.isalpha() and rest.isupper():
      # Normalize C-G / M-G -> C-S-g / M-S-g.
      return KeyChord(key=rest.lower(), ctrl=ctrl, meta=meta, shift=True)
    if shift and not (ctrl or meta):
      if rest.isalpha():
        # Standalone shifted letter S-g -> G.
        return KeyChord(key=rest.upper(), ctrl=False, meta=False, shift=False)
      raise KeySpecError(
          f"Invalid key {spec!r}: write standalone shifted symbols directly "
          "(e.g., '?' or 'G') instead of using 'S-'."
      )
    return KeyChord(key=rest, ctrl=ctrl, meta=meta, shift=shift)

  raise KeySpecError(
      f"Invalid key {spec!r}: unrecognized terminal key. Use a single "
      "printable character, a named key (Enter, Esc, Tab, Space, Up, Down, "
      "Left, Right, PgUp, PgDn, Home, End, Backspace, Delete), or C-/M-/S- "
      "chords."
  )


# Governing: docs/openspec/specs/config/spec.md#req-0002
@dataclasses.dataclass(frozen=True)
class Keymap:
  """Compiled immutable lookup table mapping `(mode, KeyChord) -> action_id`."""

  chord_to_action: Mapping[str, Mapping[KeyChord, str]]
  action_to_chords: Mapping[str, Mapping[str, tuple[KeyChord, ...]]]

  def lookup(self, mode: str, chord: KeyChord) -> str | None:
    """Returns the `action_id` bound to `chord` in `mode`, or `None`."""
    mode_map = self.chord_to_action.get(mode)
    if mode_map is None:
      return None
    return mode_map.get(chord)

  def bindings_for(self, mode: str, action_id: str) -> tuple[KeyChord, ...]:
    """Returns the ordered tuple of `KeyChord` bindings for `(mode, action_id)`."""
    mode_actions = self.action_to_chords.get(mode)
    if mode_actions is None:
      return ()
    return mode_actions.get(action_id, ())

  def format_keys(
      self,
      mode: str,
      action_id: str,
      sep: str = "/",
      max_keys: int | None = None,
  ) -> str:
    """Formats the active canonical key labels for an action (for help/hints)."""
    chords = self.bindings_for(mode, action_id)
    if max_keys is not None:
      chords = chords[:max_keys]
    if not chords:
      return "(unbound)"
    return sep.join(c.canonical() for c in chords)


# Governing: docs/openspec/specs/config/spec.md#req-0002
# Governing: docs/openspec/specs/config/spec.md#req-0004
class KeymapResolver:
  """Validates and merges TOML keybinding overrides over a host mode schema."""

  def __init__(
      self,
      schema: Mapping[str, Mapping[str, Sequence[str]]],
      required_any_actions: Mapping[str, Sequence[str]] | None = None,
  ) -> None:
    """Initializes the resolver with default bindings for each mode and action.

    Args:
      schema: Mapping `mode -> action_id -> sequence of canonical key specs`.
      required_any_actions: Optional mapping `mode -> action_ids` where leaving
        all listed actions unbound emits a validation warning (e.g., quit keys).

    Raises:
      KeySpecError: If any built-in default spec in `schema` is invalid.

    Usage Example:
      resolver = KeymapResolver({"normal": {"quit": ("q", "Q")}})
    """
    parsed_schema: dict[str, dict[str, tuple[KeyChord, ...]]] = {}
    for mode, actions in schema.items():
      parsed_actions: dict[str, tuple[KeyChord, ...]] = {}
      for action_id, specs in actions.items():
        parsed_actions[action_id] = tuple(parse_key_spec(s) for s in specs)
      parsed_schema[mode] = parsed_actions
    self._schema = parsed_schema
    self._required_any = {
        mode: tuple(actions)
        for mode, actions in (required_any_actions or {}).items()
    }

  @property
  def modes(self) -> tuple[str, ...]:
    """Returns the ordered tuple of valid mode names in the schema."""
    return tuple(self._schema)

  def resolve(
      self,
      overrides: Mapping[str, object] | None = None,
  ) -> tuple[Keymap, tuple[ValidationWarning, ...]]:
    """Merges user overrides onto schema defaults without key collisions.

    Rules enforced:
    - Unknown mode or action names emit a warning and are ignored.
    - Invalid key tokens emit an actionable warning and keep the action's
      default bindings.
    - Empty list `[]` explicitly unbinds the action.
    - Duplicate user bindings of the same key to two different actions in the
      same mode emit a warning and revert both conflicting entries to defaults.
    - Overriding a key onto action B automatically strips that key from any
      default action A that previously held it (preserving A's other keys).

    Args:
      overrides: Optional raw `[keybindings]` TOML mapping (`mode -> table`).

    Returns:
      Tuple `(Keymap, tuple[ValidationWarning, ...])`.

    Usage Example:
      keymap, warnings = resolver.resolve({"normal": {"quit": ["C-q"]}})
    """
    warnings: list[ValidationWarning] = []
    # Start with mutable copies of default bindings per mode.
    resolved_actions: dict[str, dict[str, list[KeyChord]]] = {
        mode: {act: list(chords) for act, chords in actions.items()}
        for mode, actions in self._schema.items()
    }

    if overrides is not None:
      if not isinstance(overrides, Mapping):
        warnings.append(
            ValidationWarning(
                code="invalid_keybindings_table",
                message="[keybindings] must be a TOML table.",
                section="keybindings",
            )
        )
      else:
        for mode, mode_table in overrides.items():
          if mode not in self._schema:
            warnings.append(
                ValidationWarning(
                    code="unknown_mode",
                    message=(
                        f"Unknown keybinding mode '{mode}' (valid: "
                        f"{', '.join(self._schema)})."
                    ),
                    section=f"keybindings.{mode}",
                )
            )
            continue
          if not isinstance(mode_table, Mapping):
            warnings.append(
                ValidationWarning(
                    code="invalid_mode_table",
                    message=f"[keybindings.{mode}] must be a TOML table.",
                    section=f"keybindings.{mode}",
                )
            )
            continue

          parsed_user_for_mode: dict[str, list[KeyChord]] = {}
          for action_id, raw_val in mode_table.items():
            if action_id not in self._schema[mode]:
              warnings.append(
                  ValidationWarning(
                      code="unknown_action",
                      message=(
                          f"Unknown action '{action_id}' in "
                          f"[keybindings.{mode}]."
                      ),
                      section=f"keybindings.{mode}",
                      key=action_id,
                  )
              )
              continue

            raw_specs: list[object]
            if isinstance(raw_val, str):
              raw_specs = [raw_val]
            elif isinstance(raw_val, list):
              raw_specs = list(raw_val)
            else:
              warnings.append(
                  ValidationWarning(
                      code="invalid_key_type",
                      message=(
                          f"[keybindings.{mode}].{action_id} must be a key "
                          "string or list of key strings."
                      ),
                      section=f"keybindings.{mode}",
                      key=action_id,
                  )
              )
              continue

            chords: list[KeyChord] = []
            entry_valid = True
            for item in raw_specs:
              if not isinstance(item, str):
                warnings.append(
                    ValidationWarning(
                        code="invalid_key_type",
                        message=(
                            f"Non-string key token {item!r} in "
                            f"[keybindings.{mode}].{action_id}."
                        ),
                        section=f"keybindings.{mode}",
                        key=action_id,
                    )
                )
                entry_valid = False
                break
              try:
                chord = parse_key_spec(item)
              except KeySpecError as exc:
                warnings.append(
                    ValidationWarning(
                        code="invalid_key_spec",
                        message=(
                            f"[keybindings.{mode}].{action_id}: {exc} "
                            "(See docs/KEYBINDINGS.md)"
                        ),
                        section=f"keybindings.{mode}",
                        key=action_id,
                    )
                )
                entry_valid = False
                break
              if chord not in chords:
                chords.append(chord)
            if entry_valid:
              parsed_user_for_mode[action_id] = chords

          # Detect duplicate user bindings of the same chord in the same mode.
          chord_owners: dict[KeyChord, list[str]] = {}
          for act_id, chords in parsed_user_for_mode.items():
            for chord in chords:
              chord_owners.setdefault(chord, []).append(act_id)

          conflicting_actions: set[str] = set()
          for chord, owners in chord_owners.items():
            if len(owners) > 1:
              conflicting_actions.update(owners)
              warnings.append(
                  ValidationWarning(
                      code="duplicate_user_binding",
                      message=(
                          f"Duplicate key '{chord.canonical()}' bound to "
                          f"multiple actions ({', '.join(owners)}) in "
                          f"[keybindings.{mode}]; reverting conflicting "
                          "actions to defaults."
                      ),
                      section=f"keybindings.{mode}",
                      key=chord.canonical(),
                  )
              )

          accepted_user = {
              act_id: chords
              for act_id, chords in parsed_user_for_mode.items()
              if act_id not in conflicting_actions
          }

          # Strip keys claimed by accepted user overrides from default actions
          # that were not explicitly overridden by the user.
          claimed_chords: set[KeyChord] = set()
          for chords in accepted_user.values():
            claimed_chords.update(chords)

          for act_id in list(resolved_actions[mode]):
            if act_id in accepted_user:
              resolved_actions[mode][act_id] = list(accepted_user[act_id])
            else:
              resolved_actions[mode][act_id] = [
                  c for c in resolved_actions[mode][act_id]
                  if c not in claimed_chords
              ]

    # Build final immutable lookup tables & check required-any groups.
    chord_to_action: dict[str, dict[KeyChord, str]] = {}
    action_to_chords: dict[str, dict[str, tuple[KeyChord, ...]]] = {}
    for mode, actions in resolved_actions.items():
      c2a: dict[KeyChord, str] = {}
      a2c: dict[str, tuple[KeyChord, ...]] = {}
      for act_id, chords in actions.items():
        a2c[act_id] = tuple(chords)
        for chord in chords:
          c2a[chord] = act_id
      chord_to_action[mode] = c2a
      action_to_chords[mode] = a2c

      if mode in self._required_any:
        req_group = self._required_any[mode]
        if not any(a2c.get(act) for act in req_group):
          warnings.append(
              ValidationWarning(
                  code="unbound_required_action",
                  message=(
                      f"Mode '{mode}' has no bound quit action "
                      f"({', '.join(req_group)} are all unbound)."
                  ),
                  section=f"keybindings.{mode}",
              )
          )

    return (
        Keymap(
            chord_to_action=chord_to_action,
            action_to_chords=action_to_chords,
        ),
        tuple(warnings),
    )


# Governing: docs/openspec/specs/config/spec.md#req-0002
class TerminalKeyDecoder:
  """Decodes raw `/dev/tty` byte streams into canonical `KeyChord` / `MouseEvent`."""

  _CSI_KEY_MAP: Mapping[str, KeyChord] = {
      "\x1b[A": KeyChord("Up"),
      "\x1bOA": KeyChord("Up"),
      "\x1b[B": KeyChord("Down"),
      "\x1bOB": KeyChord("Down"),
      "\x1b[C": KeyChord("Right"),
      "\x1bOC": KeyChord("Right"),
      "\x1b[D": KeyChord("Left"),
      "\x1bOD": KeyChord("Left"),
      "\x1b[5~": KeyChord("PgUp"),
      "\x1b[6~": KeyChord("PgDn"),
      "\x1b[H": KeyChord("Home"),
      "\x1bOH": KeyChord("Home"),
      "\x1b[1~": KeyChord("Home"),
      "\x1b[F": KeyChord("End"),
      "\x1bOF": KeyChord("End"),
      "\x1b[4~": KeyChord("End"),
      "\x1b[3~": KeyChord("Delete"),
      "\x1b[Z": KeyChord("Tab", shift=True),
  }

  _CSI_ARROW_LETTERS: Mapping[str, str] = {
      "A": "Up",
      "B": "Down",
      "C": "Right",
      "D": "Left",
      "H": "Home",
      "F": "End",
  }

  _CSI_TILDE_NUMS: Mapping[int, str] = {
      1: "Home",
      3: "Delete",
      4: "End",
      5: "PgUp",
      6: "PgDn",
  }

  @classmethod
  def _decode_modifier_bits(cls, mod_param: int) -> tuple[bool, bool, bool]:
    """Converts xterm/CSI-u 1-based modifier bitmask to `(ctrl, meta, shift)`."""
    bits = max(0, mod_param - 1)
    shift = bool(bits & 1)
    meta = bool(bits & 2)
    ctrl = bool(bits & 4)
    return ctrl, meta, shift

  @classmethod
  def decode_sequence(cls, seq: str) -> KeyChord | MouseEvent:
    """Decodes an already-read raw terminal escape or character string.

    Args:
      seq: Single UTF-8 character, control byte, or ANSI escape sequence.

    Returns:
      Canonical `KeyChord` or `MouseEvent`.

    Usage Example:
      chord = TerminalKeyDecoder.decode_sequence("\\x1bv")  # M-v
    """
    if not seq:
      return KeyChord("Esc")

    if m_mouse := _SGR_MOUSE_RE.match(seq):
      btn, col, row, kind = m_mouse.groups()
      return MouseEvent(
          button=int(btn), col=int(col), row=int(row), kind=kind
      )

    if seq in cls._CSI_KEY_MAP:
      return cls._CSI_KEY_MAP[seq]

    if m_csiu := _CSI_U_RE.match(seq):
      codepoint = int(m_csiu.group(1))
      mod_param = int(m_csiu.group(2) or "1")
      ctrl, meta, shift = cls._decode_modifier_bits(mod_param)
      special_cp: dict[int, str] = {
          9: "Tab",
          13: "Enter",
          27: "Esc",
          32: "Space",
          127: "Backspace",
      }
      if codepoint in special_cp:
        return KeyChord(
            key=special_cp[codepoint], ctrl=ctrl, meta=meta, shift=shift
        )
      if 32 < codepoint <= 0x10FFFF:
        ch = chr(codepoint)
        if ch.isalpha():
          if ctrl or meta:
            return KeyChord(
                key=ch.lower(),
                ctrl=ctrl,
                meta=meta,
                shift=shift or ch.isupper(),
            )
          if shift:
            return KeyChord(key=ch.upper())
        return KeyChord(
            key=ch,
            ctrl=ctrl,
            meta=meta,
            shift=shift if (ctrl or meta) else False,
        )

    if m_arrow := _CSI_MOD_ARROW_RE.match(seq):
      mod_param = int(m_arrow.group(1))
      ctrl, meta, shift = cls._decode_modifier_bits(mod_param)
      return KeyChord(
          key=cls._CSI_ARROW_LETTERS[m_arrow.group(2)],
          ctrl=ctrl,
          meta=meta,
          shift=shift,
      )

    if m_tilde := _CSI_MOD_TILDE_RE.match(seq):
      code = int(m_tilde.group(1))
      mod_param = int(m_tilde.group(2))
      if code in cls._CSI_TILDE_NUMS:
        ctrl, meta, shift = cls._decode_modifier_bits(mod_param)
        return KeyChord(
            key=cls._CSI_TILDE_NUMS[code], ctrl=ctrl, meta=meta, shift=shift
        )

    if seq == "\x1b":
      return KeyChord("Esc")
    if len(seq) == 2 and seq[0] == "\x1b":
      ch = seq[1]
      if ch == "\r" or ch == "\n":
        return KeyChord("Enter", meta=True)
      if ch == "\t":
        return KeyChord("Tab", meta=True)
      if ch in ("\x7f", "\x08"):
        return KeyChord("Backspace", meta=True)
      if ch == " ":
        return KeyChord("Space", meta=True)
      if 1 <= ord(ch) <= 26:
        return KeyChord(chr(ord(ch) + 96), ctrl=True, meta=True)
      if ch.isalpha() and ch.isupper():
        return KeyChord(ch.lower(), meta=True, shift=True)
      return KeyChord(ch, meta=True)

    # Single-byte or UTF-8 scalar
    if len(seq) == 1:
      b = ord(seq)
      if seq in ("\r", "\n"):
        return KeyChord("Enter")
      if seq == "\t":
        return KeyChord("Tab")
      if seq in ("\x7f", "\x08"):
        return KeyChord("Backspace")
      if seq == " ":
        return KeyChord("Space")
      if 1 <= b <= 26:
        return KeyChord(chr(b + 96), ctrl=True)
      return KeyChord(seq)

    return KeyChord(seq)

  @classmethod
  def decode_fd(cls, tty_fd: int) -> KeyChord | MouseEvent:
    """Reads and decodes one keystroke or mouse event from raw `tty_fd`.

    Args:
      tty_fd: Open file descriptor for `/dev/tty` in raw mode.

    Returns:
      Canonical `KeyChord` or `MouseEvent`.

    Usage Example:
      ev = TerminalKeyDecoder.decode_fd(tty_fd)
    """
    first = os.read(tty_fd, 1)
    if not first:
      return KeyChord("q")

    if first != b"\x1b":
      b0 = first[0]
      extra = 0
      if (b0 & 0xE0) == 0xC0:
        extra = 1
      elif (b0 & 0xF0) == 0xE0:
        extra = 2
      elif (b0 & 0xF8) == 0xF0:
        extra = 3
      if extra > 0:
        first += os.read(tty_fd, extra)
      return cls.decode_sequence(first.decode("utf-8", errors="replace"))

    ready, _, _ = select.select([tty_fd], [], [], 0.03)
    if not ready:
      return KeyChord("Esc")

    buf = bytearray(first)
    while len(buf) < 32:
      chunk = os.read(tty_fd, 1)
      if not chunk:
        break
      buf.extend(chunk)
      byte_val = chunk[0]
      if len(buf) == 2 and byte_val not in (ord("["), ord("O")):
        break
      if len(buf) >= 3 and 0x40 <= byte_val <= 0x7E:
        break
      more, _, _ = select.select([tty_fd], [], [], 0.005)
      if not more:
        break

    return cls.decode_sequence(bytes(buf).decode("latin1"))


_LEGACY_TOKEN_MAP: Mapping[str, KeyChord] = {
    "UP": KeyChord("Up"),
    "DOWN": KeyChord("Down"),
    "LEFT": KeyChord("Left"),
    "RIGHT": KeyChord("Right"),
    "PGUP": KeyChord("PgUp"),
    "PGDN": KeyChord("PgDn"),
    "HOME": KeyChord("Home"),
    "END": KeyChord("End"),
    "DELETE": KeyChord("Delete"),
    "ESC": KeyChord("Esc"),
    "SHIFT_TAB": KeyChord("Tab", shift=True),
    "ALT_V": KeyChord("v", meta=True),
    "ALT_LT": KeyChord("<", meta=True),
    "ALT_GT": KeyChord(">", meta=True),
}


def coerce_input_token(token: str | KeyChord | MouseEvent) -> KeyChord | MouseEvent:
  """Converts a `KeyChord`, `MouseEvent`, canonical spec, or legacy token.

  Allows callers and tests to pass either canonical `KeyChord`/`MouseEvent`
  objects or legacy raw/string tokens (`"UP"`, `"\\x07"`, `"MOUSE:..."`, etc.).

  Args:
    token: Input event object or token string.

  Returns:
    Normalized `KeyChord` or `MouseEvent`.

  Usage Example:
    chord = coerce_input_token("ALT_V")  # KeyChord(key="v", meta=True)
  """
  if isinstance(token, (KeyChord, MouseEvent)):
    return token
  if token.startswith("MOUSE:"):
    parts = token.split(":")
    return MouseEvent(
        button=int(parts[1]),
        col=int(parts[2]),
        row=int(parts[3]),
        kind=parts[4],
    )
  if token in _LEGACY_TOKEN_MAP:
    return _LEGACY_TOKEN_MAP[token]
  if len(token) == 1 or token.startswith("\x1b"):
    return TerminalKeyDecoder.decode_sequence(token)
  try:
    return parse_key_spec(token)
  except KeySpecError:
    return KeyChord(token)


# Governing: docs/openspec/specs/config/spec.md#req-0002
class KeyActionDispatcher:
  """Resolves `(mode, KeyChord)` pairs into `ActionEvent`s and runs callbacks."""

  def __init__(self, keymap: Keymap) -> None:
    """Initializes the dispatcher around a compiled `Keymap`.

    Args:
      keymap: Resolved immutable `Keymap`.

    Usage Example:
      dispatcher = KeyActionDispatcher(keymap)
    """
    self._keymap = keymap
    self._handlers: dict[tuple[str, str], Callable[[ActionEvent], object]] = {}

  @property
  def keymap(self) -> Keymap:
    """Returns the underlying compiled `Keymap`."""
    return self._keymap

  def register(
      self,
      mode: str,
      action_id: str,
      handler: Callable[[ActionEvent], object],
  ) -> None:
    """Registers a host callback for `(mode, action_id)`."""
    self._handlers[(mode, action_id)] = handler

  def resolve_action(self, mode: str, chord: KeyChord) -> ActionEvent | None:
    """Resolves `chord` in `mode` to an `ActionEvent` without invoking hooks.

    Args:
      mode: Active mode identifier.
      chord: Canonical `KeyChord`.

    Returns:
      `ActionEvent` if bound in `mode`, else `None`.

    Usage Example:
      ev = dispatcher.resolve_action("normal", KeyChord("q"))
    """
    action_id = self._keymap.lookup(mode, chord)
    if action_id is None:
      return None
    return ActionEvent(mode=mode, action_id=action_id, chord=chord)

  def dispatch(
      self, mode: str, chord: KeyChord
  ) -> tuple[ActionEvent | None, object]:
    """Resolves `chord` in `mode` and invokes its registered handler if any.

    Args:
      mode: Active mode identifier.
      chord: Canonical `KeyChord`.

    Returns:
      Tuple `(ActionEvent | None, handler_return_value)`.

    Usage Example:
      event, result = dispatcher.dispatch("normal", KeyChord("j"))
    """
    event = self.resolve_action(mode, chord)
    if event is None:
      return None, None
    handler = self._handlers.get((mode, event.action_id))
    if handler is None:
      return event, None
    return event, handler(event)
