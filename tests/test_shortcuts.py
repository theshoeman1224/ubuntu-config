"""Tests for shortcuts/manage.py. None of them touch the host's GNOME settings."""

import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from shortcuts import manage  # noqa: E402

WM = "org.gnome.desktop.wm.keybindings"
FOREIGN = f"{manage.CUSTOM_ROOT}custom0/"

CONFIG = """
[shortcuts.one]
name = "One"
binding = "<Super>t"
command = ["true"]

[shortcuts.two]
name = "Two"
binding = "<Super>c"
command = ["true", "it's", "a b"]
"""


class FakeGSettings(manage.GSettings):
    """In-memory stand-in that stores raw values the way gsettings prints them."""

    def __init__(self):
        self.data = {
            manage.MEDIA_KEYS: {manage.CUSTOM_LIST: "@as []", "screensaver": "['<Super>l']"},
            WM: {"close": "['<Alt>F4']", "minimize": "@as []"},
            "org.gnome.Terminal.Legacy.Keybindings": {"new-tab": "['<Super>t']"},
        }
        self.writes = 0
        self.lose_writes = False

    def schemas(self):
        return [target for target in self.data if ":" not in target]

    def values(self, target):
        empty = {"name": "''", "binding": "''", "command": "''"}
        return dict(self.data.get(target, empty))

    def set(self, target, key, value):
        self.writes += 1
        if not self.lose_writes:
            values = self.values(target)
            values[key] = json.dumps(value, ensure_ascii=False)
            self.data[target] = values

    def reset(self, target):
        self.writes += 1
        self.data.pop(target, None)


class CliTestCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.config = self.dir / "bindings.toml"
        self.config.write_text(CONFIG)
        self.backups = self.dir / "backups"
        self.gs = self.make_gsettings()

    def make_gsettings(self):
        return FakeGSettings()

    def run_cli(self, *argv):
        """Run a command; return its exit code and its combined output."""
        output = io.StringIO()
        ctx = manage.Context(self.gs, self.config, self.backups)
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = manage.main(list(argv), ctx)
        return code, output.getvalue()

    def edit_config(self, old, new):
        text = self.config.read_text()
        self.assertIn(old, text)
        self.config.write_text(text.replace(old, new))

    def add_foreign_shortcut(self, binding="<Super>x"):
        target = f"{manage.CUSTOM_SCHEMA}:{FOREIGN}"
        for key, value in (("name", "Mine"), ("binding", binding), ("command", "mine")):
            self.gs.set(target, key, value)
        self.gs.set(manage.MEDIA_KEYS, manage.CUSTOM_LIST, [FOREIGN])

    def entries(self):
        return manage.read_installed(self.gs).entries


class ConfigTests(CliTestCase):
    def assert_invalid(self, text, *messages):
        self.config.write_text(text)
        with self.assertRaises(manage.ShortcutError) as caught:
            manage.load_config(self.config)
        for message in messages:
            self.assertIn(message, str(caught.exception))

    def test_repository_config_is_valid(self):
        shortcuts = {s.id: s for s in manage.load_config(manage.CONFIG_PATH)}
        self.assertEqual(shortcuts["terminal"].entry.command, "ghostty")
        self.assertEqual(shortcuts["terminal"].binding, "<Super>t")
        self.assertEqual(
            shortcuts["chatgpt"].entry.command, "firefox --new-window https://chatgpt.com"
        )
        self.assertEqual(shortcuts["chatgpt"].binding, "<Super>c")

    def test_reports_all_errors_together(self):
        self.assert_invalid(
            '[shortcuts.Bad_Id]\nbinding = "Super+T"\ncommand = "ls"\nenabled = 1\ntypo = 1\n',
            "ID may only", "'name'", "'binding'", "'command'", "'enabled'", "unknown setting: typo",
        )  # fmt: skip

    def test_rejects_duplicate_ids(self):
        self.assert_invalid(CONFIG + CONFIG, "Cannot read")

    def test_rejects_duplicate_bindings_in_any_spelling(self):
        self.assert_invalid(CONFIG.replace("<Super>c", "<Mod4>T"), "already used by 'one'")

    def test_disabled_shortcut_may_share_a_binding(self):
        self.config.write_text(CONFIG.replace("<Super>c", "<Super>t") + "enabled = false\n")
        self.assertEqual(len(manage.load_config(self.config)), 2)

    def test_rejects_binding_that_would_capture_typing(self):
        self.assert_invalid(CONFIG.replace("<Super>c", "<Shift>c"), "needs a modifier")

    def test_missing_file(self):
        self.config.unlink()
        code, output = self.run_cli("list")
        self.assertEqual(code, 2)
        self.assertIn("Cannot read", output)

    def test_paths_are_relative_to_the_config_file(self):
        self.edit_config('["true"]', '["scripts/run.sh", "relative/arg"]')
        command = manage.load_config(self.config)[0].command
        self.assertEqual(command, (str(self.dir / "scripts/run.sh"), "relative/arg"))


class AcceleratorTests(unittest.TestCase):
    def test_equivalent_spellings(self):
        parse = manage.parse_accelerator
        self.assertEqual(parse("<Primary><Alt>t"), parse("<alt><Control>T"))
        self.assertNotEqual(parse("<Super>t"), parse("<Super><Shift>t"))

    def test_invalid(self):
        for text in ("", "Super+T", "<Super>", "<Bogus>t", "<Super>t "):
            self.assertIsNone(manage.parse_accelerator(text), text)


class ValidateTests(CliTestCase):
    def test_ok_and_ignores_application_local_shortcuts(self):
        self.assertEqual(self.run_cli("validate")[0], 0)

    def test_conflict_with_gnome_blocks_apply(self):
        self.gs.data[WM]["close"] = "['<Alt>F4', '<Mod4>T']"
        code, output = self.run_cli("apply")
        self.assertEqual(code, 1)
        self.assertIn(f"one: <Super>t is already used by {WM} close", output)
        self.assertEqual(self.gs.writes, 0)

    def test_conflict_with_extension(self):
        self.gs.data["org.gnome.shell.extensions.demo"] = {"key": "['<Super>c']"}
        self.assertIn("extensions.demo key", self.run_cli("validate")[1])

    def test_conflict_with_other_custom_shortcut(self):
        self.add_foreign_shortcut("<Super>t")
        code, output = self.run_cli("validate")
        self.assertEqual(code, 1)
        self.assertIn("custom shortcut 'Mine'", output)

    def test_renamed_id_conflicts_with_its_old_entry(self):
        self.run_cli("apply")
        self.edit_config("shortcuts.one", "shortcuts.renamed")
        code, output = self.run_cli("apply")
        self.assertEqual(code, 1)
        self.assertIn("remove one", output)

    def test_missing_and_non_executable_commands(self):
        script = self.dir / "run.sh"
        script.touch(mode=0o644)
        self.edit_config('["true"]', '["./run.sh"]')
        self.edit_config('["true", ', '["no-such-program-here", ')
        code, output = self.run_cli("validate")
        self.assertEqual(code, 1)
        self.assertIn("one: command not found or not executable", output)
        self.assertIn("two: command not found or not executable", output)
        script.chmod(0o755)
        self.assertNotIn("one:", self.run_cli("validate")[1])

    def test_disabled_shortcuts_are_not_checked(self):
        self.edit_config('command = ["true"]', 'command = ["no-such-program"]\nenabled = false')
        self.assertEqual(self.run_cli("validate")[0], 0)


class LifecycleTests(CliTestCase):
    """These also run against the real gsettings program, in IsolatedGSettingsTests."""

    def test_apply_then_uninstall_preserves_other_shortcuts(self):
        self.add_foreign_shortcut()
        before = self.entries()
        self.assertEqual(self.run_cli("apply")[0], 0)
        entries = self.entries()
        self.assertEqual(entries[FOREIGN], before[FOREIGN])
        self.assertEqual(
            entries[manage.managed_path("two")],
            manage.Entry("Two", "<Super>c", "true 'it'\"'\"'s' 'a b'"),
        )
        self.assertEqual(self.run_cli("status")[0], 0)
        self.assertEqual(self.run_cli("uninstall")[0], 0)
        self.assertEqual(self.entries(), before)

    def test_apply_is_idempotent(self):
        self.run_cli("apply")
        before = self.entries()
        code, output = self.run_cli("apply")
        self.assertEqual((code, output), (0, "Already up to date.\n"))
        self.assertEqual(self.entries(), before)
        self.assertEqual(len(list(self.backups.iterdir())), 1)

    def test_remove_one(self):
        self.run_cli("apply")
        self.assertEqual(self.run_cli("remove", "one")[0], 0)
        self.assertEqual(list(self.entries()), [manage.managed_path("two")])

    def test_shortcuts_can_swap_bindings(self):
        self.run_cli("apply")
        self.edit_config("<Super>t", "PLACEHOLDER")
        self.edit_config("<Super>c", "<Super>t")
        self.edit_config("PLACEHOLDER", "<Super>c")
        self.assertEqual(self.run_cli("apply")[0], 0)
        bindings = [entry.binding for entry in self.entries().values()]
        self.assertEqual(bindings, ["<Super>c", "<Super>t"])


class ApplyTests(CliTestCase):
    def test_dry_run_writes_nothing(self):
        code, output = self.run_cli("apply", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("+ one: <Super>t -> true", output)
        self.assertEqual(self.gs.writes, 0)
        self.assertFalse(self.backups.exists())

    def test_disabling_unregisters(self):
        self.run_cli("apply")
        self.edit_config('command = ["true"]', 'command = ["true"]\nenabled = false')
        self.assertIn("one: disabled in bindings.toml but still installed", self.run_cli("status")[1])
        self.run_cli("apply")
        self.assertEqual(list(self.entries()), [manage.managed_path("two")])
        self.assertEqual(self.run_cli("status")[0], 0)

    def test_status_reports_differences_and_leftovers(self):
        self.assertIn("one: not installed", self.run_cli("status")[1])
        self.run_cli("apply")
        self.edit_config('"One"', '"Uno"')
        self.edit_config("shortcuts.two", "shortcuts.three")
        code, output = self.run_cli("status")
        self.assertEqual(code, 1)
        self.assertIn("name: 'One' -> 'Uno'", output)
        self.assertIn("three: not installed", output)
        self.assertIn("two: installed but no longer in bindings.toml", output)

    def test_remove_works_with_broken_config(self):
        self.run_cli("apply")
        self.config.write_text("not toml")
        self.assertEqual(self.run_cli("remove", "one")[0], 0)

    def test_remove_unknown_id(self):
        self.add_foreign_shortcut()
        writes = self.gs.writes
        code, output = self.run_cli("remove", "custom0")
        self.assertEqual(code, 2)
        self.assertIn("No managed shortcut 'custom0'", output)
        self.assertEqual(self.gs.writes, writes)

    def test_lost_writes_are_reported(self):
        self.gs.lose_writes = True
        code, output = self.run_cli("apply")
        self.assertEqual(code, 2)
        self.assertIn("did not store the changes", output)
        self.assertIn("To restore the previous state: sh ", output)

    def test_no_changes_without_a_backup(self):
        self.backups.write_text("a file is in the way")
        code, output = self.run_cli("apply")
        self.assertEqual(code, 2)
        self.assertIn("Nothing was changed", output)
        self.assertEqual(self.gs.writes, 0)


def isolated_environment(directory: Path) -> dict[str, str]:
    """Point gsettings at a file in directory and cut it off from the real settings.

    If the keyfile backend were missing, GLib would fall back to dconf. The
    unreachable session bus makes such writes fail instead of reaching the host.
    """
    return {
        **os.environ,
        "GSETTINGS_BACKEND": "keyfile",
        "XDG_CONFIG_HOME": str(directory),
        "DBUS_SESSION_BUS_ADDRESS": "unix:path=/nonexistent",
    }


def gnome_available() -> bool:
    if shutil.which("gsettings") is None:
        return False
    result = subprocess.run(["gsettings", "list-schemas"], capture_output=True, text=True)
    return manage.MEDIA_KEYS in result.stdout.split()


@unittest.skipUnless(gnome_available(), "requires gsettings and the GNOME schemas")
class IsolatedGSettingsTests(LifecycleTests):
    def make_gsettings(self):
        self.env = isolated_environment(self.dir / "config")
        return manage.GSettings(self.env)

    def test_backup_restores_previous_state(self):
        self.add_foreign_shortcut()
        self.run_cli("apply")
        before = self.entries()
        for backup in self.backups.iterdir():
            backup.unlink()
        self.run_cli("uninstall")
        self.assertNotEqual(self.entries(), before)
        [backup] = self.backups.iterdir()
        subprocess.run(["sh", str(backup)], env=self.env, check=True)
        self.assertEqual(self.entries(), before)

    def test_detects_conflicts_in_real_schemas(self):
        self.gs.set(WM, "close", ["<Super>t"])
        self.assertIn(f"{WM} close", self.run_cli("validate")[1])


if __name__ == "__main__":
    unittest.main()
