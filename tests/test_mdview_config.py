"""Unit tests for `tui_keybindings` and `mdview_config`."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

_SCRIPTS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "scripts")
)
if _SCRIPTS_DIR not in sys.path:
  sys.path.insert(0, _SCRIPTS_DIR)

import mdview_config
import tui_keybindings


class KeySpecParserTests(unittest.TestCase):
  """Tests strict Emacs/tmux key notation parsing and normalization."""

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  def test_parses_single_printable_named_and_modified_chords(self) -> None:
    self.assertEqual(tui_keybindings.parse_key_spec("a"), tui_keybindings.KeyChord("a"))
    self.assertEqual(tui_keybindings.parse_key_spec("A"), tui_keybindings.KeyChord("A"))
    self.assertEqual(tui_keybindings.parse_key_spec("?"), tui_keybindings.KeyChord("?"))
    self.assertEqual(tui_keybindings.parse_key_spec("Enter"), tui_keybindings.KeyChord("Enter"))
    self.assertEqual(
        tui_keybindings.parse_key_spec("C-g"),
        tui_keybindings.KeyChord("g", ctrl=True),
    )
    self.assertEqual(
        tui_keybindings.parse_key_spec("M-v"),
        tui_keybindings.KeyChord("v", meta=True),
    )
    self.assertEqual(
        tui_keybindings.parse_key_spec("C-M-z"),
        tui_keybindings.KeyChord("z", ctrl=True, meta=True),
    )
    self.assertEqual(
        tui_keybindings.parse_key_spec("S-Tab"),
        tui_keybindings.KeyChord("Tab", shift=True),
    )
    self.assertEqual(
        tui_keybindings.parse_key_spec("C-S-g"),
        tui_keybindings.KeyChord("g", ctrl=True, shift=True),
    )
    self.assertEqual(
        tui_keybindings.parse_key_spec("M-<"),
        tui_keybindings.KeyChord("<", meta=True),
    )
    self.assertEqual(
        tui_keybindings.parse_key_spec("C-+"),
        tui_keybindings.KeyChord("+", ctrl=True),
    )
    self.assertEqual(
        tui_keybindings.parse_key_spec("M-+"),
        tui_keybindings.KeyChord("+", meta=True),
    )

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  def test_normalizes_uppercase_modified_letter_to_explicit_shift(self) -> None:
    self.assertEqual(
        tui_keybindings.parse_key_spec("C-G"),
        tui_keybindings.KeyChord("g", ctrl=True, shift=True),
    )
    self.assertEqual(tui_keybindings.parse_key_spec("C-G").canonical(), "C-S-g")
    self.assertEqual(
        tui_keybindings.parse_key_spec("M-V"),
        tui_keybindings.KeyChord("v", meta=True, shift=True),
    )

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  def test_rejects_non_canonical_aliases_and_non_terminal_modifiers(self) -> None:
    for bad in (
        "Ctrl+g",
        "Alt+v",
        "Shift+Tab",
        "Escape",
        "Return",
        "Super-a",
        "s-a",
        "Cmd+k",
        "Win-x",
        "Hyper-a",
        "H-a",
        "M-C-g",
        "c-g",
        " ",
        "",
    ):
      with self.subTest(bad=bad):
        with self.assertRaises(tui_keybindings.KeySpecError):
          tui_keybindings.parse_key_spec(bad)


class TerminalKeyDecoderTests(unittest.TestCase):
  """Tests raw terminal byte/escape sequence decoding into `KeyChord`."""

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  def test_decodes_control_meta_csi_csiu_and_mouse_sequences(self) -> None:
    dec = tui_keybindings.TerminalKeyDecoder.decode_sequence
    self.assertEqual(dec("\x07"), tui_keybindings.KeyChord("g", ctrl=True))
    self.assertEqual(dec("\x1bv"), tui_keybindings.KeyChord("v", meta=True))
    self.assertEqual(dec("\x1b<"), tui_keybindings.KeyChord("<", meta=True))
    self.assertEqual(dec("\x1b[Z"), tui_keybindings.KeyChord("Tab", shift=True))
    self.assertEqual(dec("\x1b[103;5u"), tui_keybindings.KeyChord("g", ctrl=True))
    self.assertEqual(
        dec("\x1b[103;6u"),
        tui_keybindings.KeyChord("g", ctrl=True, shift=True),
    )
    self.assertEqual(dec("\x1b[27u"), tui_keybindings.KeyChord("Esc"))
    self.assertEqual(dec("\r"), tui_keybindings.KeyChord("Enter"))
    self.assertEqual(dec(" "), tui_keybindings.KeyChord("Space"))
    self.assertEqual(
        dec("\x1b[<64;10;20M"),
        tui_keybindings.MouseEvent(button=64, col=10, row=20, kind="M"),
    )


class KeymapResolverAndDispatcherTests(unittest.TestCase):
  """Tests KeymapResolver collision stripping, validation, and dispatching."""

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  # Verifies: docs/openspec/specs/config/spec.md#req-0002 KeymapResolver.resolve/provides[1] positive
  # Verifies: docs/openspec/specs/config/spec.md#req-0002 KeymapResolver.resolve/provides[2] positive
  def test_rebinding_ctrl_g_in_ask_input_overrides_default_cleanly(self) -> None:
    resolver = tui_keybindings.KeymapResolver(
        mdview_config.DEFAULT_KEYBINDING_SCHEMA
    )
    keymap, warnings = resolver.resolve({
        "ask_input": {
            "cancel": ["C-g", "Esc"],
            "external_editor": ["C-e"],
        }
    })
    self.assertEqual(warnings, ())
    self.assertEqual(
        keymap.lookup("ask_input", tui_keybindings.parse_key_spec("C-g")),
        "cancel",
    )
    self.assertEqual(
        keymap.lookup("ask_input", tui_keybindings.parse_key_spec("C-e")),
        "external_editor",
    )
    # Other modes retain defaults untouched.
    self.assertEqual(
        keymap.lookup("normal", tui_keybindings.parse_key_spec("a")),
        "ask",
    )

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  def test_overriding_key_strips_it_from_previous_default_action_only(self) -> None:
    resolver = tui_keybindings.KeymapResolver({
        "normal": {
            "move_down": ("j", "Down"),
            "ask": ("a",),
        }
    })
    keymap, warnings = resolver.resolve({"normal": {"ask": ["j"]}})
    self.assertEqual(warnings, ())
    self.assertEqual(
        keymap.lookup("normal", tui_keybindings.KeyChord("j")), "ask"
    )
    self.assertEqual(
        keymap.bindings_for("normal", "move_down"),
        (tui_keybindings.KeyChord("Down"),),
    )

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  def test_empty_list_unbinds_action_without_error(self) -> None:
    resolver = tui_keybindings.KeymapResolver({
        "normal": {"help": ("?", "h"), "quit_export": ("q",)}
    })
    keymap, warnings = resolver.resolve({"normal": {"help": []}})
    self.assertEqual(warnings, ())
    self.assertEqual(keymap.bindings_for("normal", "help"), ())
    self.assertIsNone(keymap.lookup("normal", tui_keybindings.KeyChord("?")))

  # Governing: docs/openspec/specs/config/spec.md#req-0004
  # Verifies: docs/openspec/specs/config/spec.md#req-0002 KeymapResolver.resolve/provides[1] negative
  def test_duplicate_user_binding_emits_warning_and_reverts_conflicting_entries(self) -> None:
    resolver = tui_keybindings.KeymapResolver(
        mdview_config.DEFAULT_KEYBINDING_SCHEMA
    )
    keymap, warnings = resolver.resolve({
        "normal": {
            "ask": ["a"],
            "approve": ["a"],
        }
    })
    codes = [w.code for w in warnings]
    self.assertIn("duplicate_user_binding", codes)
    # Conflicting entries revert to defaults cleanly (no duplicate keys).
    self.assertEqual(
        keymap.lookup("normal", tui_keybindings.KeyChord("a")), "ask"
    )
    self.assertEqual(
        keymap.lookup("normal", tui_keybindings.KeyChord("A")), "approve"
    )

  # Governing: docs/openspec/specs/config/spec.md#req-0004
  # Verifies: docs/openspec/specs/config/spec.md#req-0002 KeymapResolver.resolve/requires[1] negative
  def test_unknown_mode_emits_warning_and_preserves_defaults(self) -> None:
    resolver = tui_keybindings.KeymapResolver(
        mdview_config.DEFAULT_KEYBINDING_SCHEMA
    )
    keymap, warnings = resolver.resolve({"bogus_mode": {"quit_export": ["q"]}})
    self.assertTrue(any(w.code == "unknown_mode" for w in warnings))
    self.assertEqual(
        keymap.lookup("normal", tui_keybindings.KeyChord("q")), "quit_export"
    )

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  def test_dispatcher_invokes_registered_host_callback(self) -> None:
    resolver = tui_keybindings.KeymapResolver({"normal": {"quit": ("q", "C-q")}})
    keymap, _ = resolver.resolve(None)
    dispatcher = tui_keybindings.KeyActionDispatcher(keymap)
    seen: list[tui_keybindings.ActionEvent] = []
    dispatcher.register("normal", "quit", lambda ev: seen.append(ev) or "BYE")
    ev, ret = dispatcher.dispatch("normal", tui_keybindings.parse_key_spec("C-q"))
    self.assertIsNotNone(ev)
    self.assertEqual(ev.action_id, "quit")
    self.assertEqual(ret, "BYE")
    self.assertEqual(len(seen), 1)


class MdviewConfigLoaderTests(unittest.TestCase):
  """Tests TOML config precedence, `[ask]` settings, and `--check-config`."""

  # Governing: docs/openspec/specs/config/spec.md#req-0001
  def test_default_startup_without_config_file_emits_no_warnings(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      cfg = mdview_config.load_config(environ={"XDG_CONFIG_HOME": tmpdir})
      self.assertIsNone(cfg.config_path)
      self.assertEqual(cfg.warnings, ())
      rc, report = mdview_config.format_check_config_report(cfg)
      self.assertEqual(rc, 0)
      self.assertIn("OK", report)

  # Governing: docs/openspec/specs/config/spec.md#req-0001
  def test_missing_explicit_config_falls_back_with_warning(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      missing = os.path.join(tmpdir, "does_not_exist.toml")
      cfg = mdview_config.load_config(cli_config=missing, environ={})
      self.assertTrue(any(w.code == "missing_explicit_config" for w in cfg.warnings))
      rc, _ = mdview_config.format_check_config_report(cfg)
      self.assertEqual(rc, 1)

  # Governing: docs/openspec/specs/config/spec.md#req-0001
  def test_config_path_precedence_cli_over_env_over_xdg(self) -> None:
    p1, exp1 = mdview_config.resolve_config_path(
        cli_config="/a/cli.toml",
        environ={"MDVIEW_CONFIG": "/b/env.toml", "XDG_CONFIG_HOME": "/c"},
    )
    self.assertEqual((p1, exp1), ("/a/cli.toml", True))
    p2, exp2 = mdview_config.resolve_config_path(
        cli_config=None,
        environ={"MDVIEW_CONFIG": "/b/env.toml", "XDG_CONFIG_HOME": "/c"},
    )
    self.assertEqual((p2, exp2), ("/b/env.toml", True))
    p3, exp3 = mdview_config.resolve_config_path(
        cli_config=None,
        environ={"XDG_CONFIG_HOME": "/c"},
    )
    self.assertEqual((p3, exp3), ("/c/mdview/config.toml", False))

  # Governing: docs/openspec/specs/config/spec.md#req-0003
  def test_env_var_overrides_toml_backend_command_and_passes_subtables(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      cfg_path = os.path.join(tmpdir, "config.toml")
      with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(
            '[ask]\n'
            'command = "backend-a"\n'
            'compact_height_pct = 30\n'
            'expanded_height_pct = 70\n'
            'max_history_turns = 8\n'
            'max_excerpt_lines = 50\n'
            '\n'
            '[ask.jetski]\n'
            'fast_model = "gemini-flash-next"\n'
        )
      cfg = mdview_config.load_config(
          cli_config=cfg_path,
          environ={"MDVIEW_ASK_CMD": "backend-b --flag"},
      )
      self.assertEqual(cfg.warnings, ())
      self.assertEqual(cfg.ask.command, "backend-b --flag")
      self.assertEqual(cfg.ask.compact_height_pct, 30)
      self.assertEqual(cfg.ask.expanded_height_pct, 70)
      self.assertEqual(cfg.ask.max_history_turns, 8)
      self.assertEqual(cfg.ask.max_excerpt_lines, 50)

  # Governing: docs/openspec/specs/config/spec.md#req-0003
  # Governing: docs/openspec/specs/config/spec.md#req-0004
  def test_invalid_height_order_reverts_both_heights_with_warning(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      cfg_path = os.path.join(tmpdir, "config.toml")
      with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(
            "[ask]\n"
            "compact_height_pct = 50\n"
            "expanded_height_pct = 45\n"
        )
      cfg = mdview_config.load_config(cli_config=cfg_path, environ={})
      self.assertTrue(
          any(w.code == "invalid_ask_height_order" for w in cfg.warnings)
      )
      self.assertEqual(
          cfg.ask.compact_height_pct, mdview_config.DEFAULT_ASK_COMPACT_HEIGHT_PCT
      )
      self.assertEqual(
          cfg.ask.expanded_height_pct, mdview_config.DEFAULT_ASK_EXPANDED_HEIGHT_PCT
      )

  # Governing: docs/openspec/specs/config/spec.md#req-0002
  # Governing: docs/openspec/specs/config/spec.md#req-0004
  def test_non_canonical_and_super_keys_warn_and_fail_check_config(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      cfg_path = os.path.join(tmpdir, "config.toml")
      with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(
            '[keybindings.normal]\n'
            'quit_export = ["Ctrl+q"]\n'
            'ask = ["Super-a"]\n'
        )
      cfg = mdview_config.load_config(cli_config=cfg_path, environ={})
      rc, report = mdview_config.format_check_config_report(cfg)
      self.assertEqual(rc, 1)
      self.assertIn("C-", report)
      self.assertIn("Super", report)
      # Defaults remain active for the invalid entries.
      self.assertEqual(
          cfg.keymap.lookup("normal", tui_keybindings.KeyChord("q")),
          "quit_export",
      )
      self.assertEqual(
          cfg.keymap.lookup("normal", tui_keybindings.KeyChord("a")),
          "ask",
      )

  # Governing: docs/openspec/specs/config/spec.md#req-0004
  def test_malformed_toml_does_not_crash_and_uses_defaults(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      cfg_path = os.path.join(tmpdir, "bad.toml")
      with open(cfg_path, "w", encoding="utf-8") as f:
        f.write("[ask\nbroken = [1, 2\n")
      cfg = mdview_config.load_config(cli_config=cfg_path, environ={})
      self.assertTrue(any(w.code == "toml_syntax_error" for w in cfg.warnings))
      self.assertEqual(
          cfg.keymap.lookup("normal", tui_keybindings.KeyChord("q")),
          "quit_export",
      )

  # Governing: docs/openspec/specs/config/spec.md#req-0001
  # Governing: docs/openspec/specs/config/spec.md#req-0004
  def test_include_overlay_deep_merges_and_warns_nonfatally_on_missing_include(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      overlay_path = os.path.join(tmpdir, "overlay.toml")
      with open(overlay_path, "w", encoding="utf-8") as f:
        f.write(
            "[ask]\n"
            'command = "custom-ask --fast"\n'
            "\n"
            "[keybindings.normal]\n"
            'ask = ["A"]\n'
        )
      base_path = os.path.join(tmpdir, "config.toml")
      missing_path = os.path.join(tmpdir, "missing.toml")
      with open(base_path, "w", encoding="utf-8") as f:
        f.write(
            f'include = ["overlay.toml", "{missing_path}"]\n'
            "\n"
            "[ask]\n"
            "compact_height_pct = 30\n"
            'command = "base-ask"\n'
            "\n"
            "[keybindings.normal]\n"
            'toggle_ask_drawer = ["T"]\n'
        )

      cfg = mdview_config.load_config(cli_config=base_path, environ={})
      # Overlay overrides [ask].command while preserving base compact_height_pct
      # and base keybindings.
      self.assertEqual(cfg.ask.command, "custom-ask --fast")
      self.assertEqual(cfg.ask.compact_height_pct, 30)
      self.assertEqual(
          cfg.keymap.lookup("normal", tui_keybindings.KeyChord("A")), "ask"
      )
      self.assertEqual(
          cfg.keymap.lookup("normal", tui_keybindings.KeyChord("T")),
          "toggle_ask_drawer",
      )
      # Missing included file emits non-fatal warning without aborting load.
      missing_warns = [w for w in cfg.warnings if w.code == "missing_include"]
      self.assertEqual(len(missing_warns), 1)
      self.assertIn(missing_path, missing_warns[0].message)

  # Governing: docs/openspec/specs/config/spec.md#req-0001
  # Governing: docs/openspec/specs/config/spec.md#req-0004
  def test_include_cycle_emits_warning_without_infinite_recursion(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      a_path = os.path.join(tmpdir, "a.toml")
      b_path = os.path.join(tmpdir, "b.toml")
      with open(a_path, "w", encoding="utf-8") as f:
        f.write('include = ["b.toml"]\n[ask]\ncompact_height_pct = 30\n')
      with open(b_path, "w", encoding="utf-8") as f:
        f.write('include = ["a.toml"]\n[ask]\nexpanded_height_pct = 70\n')
      cfg = mdview_config.load_config(cli_config=a_path, environ={})
      self.assertEqual(cfg.ask.compact_height_pct, 30)
      self.assertEqual(cfg.ask.expanded_height_pct, 70)
      self.assertTrue(any(w.code == "include_cycle" for w in cfg.warnings))

  # Governing: docs/openspec/specs/config/spec.md#req-0004
  def test_unbinding_all_normal_quit_actions_emits_warning(self) -> None:
    with tempfile.TemporaryDirectory() as tmpdir:
      cfg_path = os.path.join(tmpdir, "noquit.toml")
      with open(cfg_path, "w", encoding="utf-8") as f:
        f.write(
            "[keybindings.normal]\n"
            "quit_export = []\n"
            "quit_no_export = []\n"
        )
      cfg = mdview_config.load_config(cli_config=cfg_path, environ={})
      self.assertTrue(
          any(w.code == "unbound_required_action" for w in cfg.warnings)
      )


if __name__ == "__main__":
  unittest.main()
