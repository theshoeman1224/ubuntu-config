#!/usr/bin/env python3
"""Manage GNOME custom keyboard shortcuts declared in bindings.toml."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

CONFIG_PATH = Path(__file__).resolve().parent / "bindings.toml"

MEDIA_KEYS = "org.gnome.settings-daemon.plugins.media-keys"
CUSTOM_LIST = "custom-keybindings"
CUSTOM_SCHEMA = f"{MEDIA_KEYS}.custom-keybinding"
CUSTOM_ROOT = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/"
# Ownership is recorded in the path itself, so no separate state file is needed.
MANAGED_PREFIX = f"{CUSTOM_ROOT}ubuntu-config-"

# Schemas whose shortcuts are active desktop-wide. Application-local ones
# (such as GNOME Terminal's) are left out because they cannot conflict globally.
GLOBAL_SCHEMAS = {
    MEDIA_KEYS,
    "org.gnome.desktop.wm.keybindings",
    "org.gnome.mutter.keybindings",
    "org.gnome.mutter.wayland.keybindings",
    "org.gnome.shell.keybindings",
    "org.freedesktop.ibus.general.hotkey",
    "org.freedesktop.ibus.panel.emoji",
}
EXTENSION_SCHEMAS = "org.gnome.shell.extensions."

MODIFIERS = {
    "primary": "ctrl", "control": "ctrl", "ctrl": "ctrl", "ctl": "ctrl",
    "shift": "shift", "shft": "shift",
    "alt": "alt", "mod1": "alt",
    "super": "super", "mod4": "super",
    "hyper": "hyper", "meta": "meta",
}  # fmt: skip

Accelerator = tuple[frozenset[str], str]


class ShortcutError(Exception):
    """An error to report to the user without a traceback."""


# --- Configuration -----------------------------------------------------------


@dataclass(frozen=True)
class Entry:
    """A custom keybinding as GNOME stores it."""

    name: str
    binding: str
    command: str


@dataclass(frozen=True)
class Shortcut:
    id: str
    name: str
    binding: str
    command: tuple[str, ...]
    enabled: bool = True

    @property
    def path(self) -> str:
        return managed_path(self.id)

    @property
    def entry(self) -> Entry:
        # GNOME splits this string with shell quoting rules but runs no shell.
        return Entry(self.name, self.binding, shlex.join(self.command))


def managed_path(shortcut_id: str) -> str:
    return f"{MANAGED_PREFIX}{shortcut_id}/"


def managed_id(path: str) -> str | None:
    """Return the shortcut ID if this repository owns the path."""
    if not path.startswith(MANAGED_PREFIX):
        return None
    return path.removeprefix(MANAGED_PREFIX).rstrip("/")


def parse_accelerator(text: str) -> Accelerator | None:
    """Normalize an accelerator so that equivalent spellings compare equal."""
    match = re.fullmatch(r"((?:<\w+>)*)(\w+)", text)
    if not match:
        return None
    names = [name.lower() for name in re.findall(r"\w+", match[1])]
    if any(name not in MODIFIERS for name in names):
        return None
    return frozenset(MODIFIERS[name] for name in names), match[2].lower()


def resolve_command(command: list[str], base: Path) -> tuple[str, ...]:
    """Make a program given as a path absolute; leave bare names to PATH."""
    program = command[0]
    if "/" in program:
        program = os.path.normpath(base / Path(program).expanduser())
    return (program, *command[1:])


def _is_text(value: object) -> bool:
    return isinstance(value, str) and value.strip() != "" and value.isprintable()


def _entry_errors(shortcut_id: str, raw: object) -> list[str]:
    if not isinstance(raw, dict):
        return ["must be a table"]
    errors = []
    if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", shortcut_id):
        errors.append("ID may only contain lowercase letters, digits and single hyphens")
    if unknown := sorted(raw.keys() - {"name", "binding", "command", "enabled"}):
        errors.append(f"unknown setting: {', '.join(unknown)}")
    if not _is_text(raw.get("name")):
        errors.append("'name' must be a non-empty string")
    command = raw.get("command")
    if not isinstance(command, list) or not command or not all(map(_is_text, command)):
        errors.append("'command' must be a non-empty list of non-empty strings")
    if not isinstance(raw.get("enabled", True), bool):
        errors.append("'enabled' must be true or false")

    binding = raw.get("binding")
    accelerator = parse_accelerator(binding) if isinstance(binding, str) else None
    if accelerator is None:
        errors.append(f"'binding' must look like \"<Super>t\", got {binding!r}")
    elif accelerator[0] <= {"shift"} and len(accelerator[1]) == 1:
        errors.append(f"'binding' {binding!r} needs a modifier such as <Super>")
    return errors


def load_config(path: Path) -> list[Shortcut]:
    """Load bindings.toml, reporting every problem found in it at once."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise ShortcutError(f"Cannot read {path}: {error}") from error

    table = data.pop("shortcuts", {})
    errors = [f"unknown top-level setting: {key}" for key in data]
    if not isinstance(table, dict):
        errors.append("'shortcuts' must be a table")
        table = {}

    shortcuts: list[Shortcut] = []
    used: dict[Accelerator | None, str] = {}
    for shortcut_id, raw in table.items():
        if entry_errors := _entry_errors(shortcut_id, raw):
            errors += [f"{shortcut_id}: {error}" for error in entry_errors]
            continue
        shortcut = Shortcut(
            id=shortcut_id,
            name=raw["name"],
            binding=raw["binding"],
            command=resolve_command(raw["command"], path.parent),
            enabled=raw.get("enabled", True),
        )
        shortcuts.append(shortcut)
        if shortcut.enabled:
            other = used.setdefault(parse_accelerator(shortcut.binding), shortcut_id)
            if other != shortcut_id:
                errors.append(f"{shortcut_id}: {shortcut.binding} is already used by '{other}'")
    if errors:
        raise ShortcutError("\n  ".join([f"Invalid configuration in {path}:", *errors]))
    return shortcuts


# --- GSettings ---------------------------------------------------------------


class GSettings:
    """Thin wrapper around the gsettings command."""

    def __init__(self, env: Mapping[str, str] | None = None) -> None:
        self._env = env

    def _run(self, *args: str) -> str:
        try:
            result = subprocess.run(
                ["gsettings", *args], env=self._env, capture_output=True, text=True
            )
        except FileNotFoundError as error:
            raise ShortcutError("'gsettings' was not found; is this a GNOME system?") from error
        if result.returncode != 0:
            raise ShortcutError(f"gsettings {args[0]} failed: {result.stderr.strip()}")
        return result.stdout

    def schemas(self) -> list[str]:
        return self._run("list-schemas").split()

    def values(self, target: str) -> dict[str, str]:
        """Return the raw value of each key in SCHEMA or SCHEMA:PATH."""
        lines = self._run("list-recursively", target).splitlines()
        return {key: raw for _, key, raw in (line.split(" ", 2) for line in lines)}

    def set(self, target: str, key: str, value: str | list[str]) -> None:
        # JSON strings and string lists are also valid GVariant text.
        self._run("set", target, key, json.dumps(value, ensure_ascii=False))

    def reset(self, target: str) -> None:
        self._run("reset-recursively", target)


def decode(raw: str) -> str | list[str]:
    """Decode GVariant text holding a string or a list of strings."""
    return ast.literal_eval(raw.removeprefix("@as "))


@dataclass
class Installed:
    """The custom keybindings currently registered with GNOME, by path."""

    entries: dict[str, Entry] = field(default_factory=dict)

    @property
    def managed(self) -> dict[str, Entry]:
        return {id_: entry for path, entry in self.entries.items() if (id_ := managed_id(path))}


def read_installed(gs: GSettings) -> Installed:
    installed = Installed()
    for path in decode(gs.values(MEDIA_KEYS)[CUSTOM_LIST]):
        raw = gs.values(f"{CUSTOM_SCHEMA}:{path}")
        installed.entries[path] = Entry(*(decode(raw[key]) for key in ("name", "binding", "command")))
    return installed


# --- Checks ------------------------------------------------------------------


def find_command_problems(shortcuts: Iterable[Shortcut]) -> list[str]:
    return [
        f"{s.id}: command not found or not executable: {s.command[0]}"
        for s in shortcuts
        if s.enabled and shutil.which(s.command[0]) is None
    ]


def find_conflicts(shortcuts: list[Shortcut], installed: Installed, gs: GSettings) -> list[str]:
    """Find enabled shortcuts whose keys are taken by something else."""
    wanted = {parse_accelerator(s.binding): s for s in shortcuts if s.enabled}
    conflicts = []

    def check(binding: str, owner: str) -> None:
        if shortcut := wanted.get(parse_accelerator(binding)):
            conflicts.append(f"{shortcut.id}: {shortcut.binding} is already used by {owner}")

    for schema in gs.schemas():
        if schema in GLOBAL_SCHEMAS or schema.startswith(EXTENSION_SCHEMAS):
            for key, raw in gs.values(schema).items():
                if key != CUSTOM_LIST and raw.startswith("['"):
                    for binding in decode(raw):
                        check(binding, f"{schema} {key}")

    configured = {s.path for s in shortcuts}
    for path, entry in installed.entries.items():
        if path in configured:
            continue
        owner = f"custom shortcut '{entry.name}'"
        if id_ := managed_id(path):
            owner += f", no longer in bindings.toml (to delete it: remove {id_})"
        check(entry.binding, owner)
    return conflicts


# --- Changes -----------------------------------------------------------------


@dataclass(frozen=True)
class Change:
    """A transition for one managed shortcut; None means not registered."""

    id: str
    before: Entry | None
    after: Entry | None

    def __str__(self) -> str:
        if self.before is None:
            return f"+ {self.id}: {self.after.binding} -> {self.after.command}"
        if self.after is None:
            return f"- {self.id}: {self.before.binding} -> {self.before.command}"
        details = [
            f"\n    {name}: {old!r} -> {new!r}"
            for name in ("name", "binding", "command")
            if (old := getattr(self.before, name)) != (new := getattr(self.after, name))
        ]
        return f"~ {self.id}:{''.join(details)}"


def plan_apply(shortcuts: Iterable[Shortcut], installed: Installed) -> list[Change]:
    managed = installed.managed
    changes = (Change(s.id, managed.get(s.id), s.entry if s.enabled else None) for s in shortcuts)
    return [change for change in changes if change.before != change.after]


def plan_removal(ids: Iterable[str], installed: Installed) -> list[Change]:
    managed = installed.managed
    return [Change(id_, managed[id_], None) for id_ in ids]


def default_backup_dir() -> Path:
    state_home = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state"
    return Path(state_home) / "ubuntu-config/backups"


def write_backup(gs: GSettings, installed: Installed, directory: Path) -> Path:
    """Save all custom keybindings as a script that restores them."""
    values = [
        (f"{CUSTOM_SCHEMA}:{path}", key, raw)
        for path in installed.entries
        for key, raw in gs.values(f"{CUSTOM_SCHEMA}:{path}").items()
    ]
    values.append((MEDIA_KEYS, CUSTOM_LIST, gs.values(MEDIA_KEYS)[CUSTOM_LIST]))
    now = datetime.now()
    lines = [
        "#!/bin/sh",
        f"# GNOME custom keyboard shortcuts as of {now:%Y-%m-%d %H:%M:%S}.",
        "# Run this file with sh to restore them.",
        "set -e",
        *(shlex.join(["gsettings", "set", *value]) for value in values),
    ]
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    backup = directory / f"shortcuts-{now:%Y%m%d-%H%M%S-%f}.sh"
    backup.touch(mode=0o600)
    backup.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return backup


def execute(gs: GSettings, installed: Installed, changes: list[Change], backup_dir: Path) -> None:
    """Back up, make the changes, then confirm that they were stored."""
    try:
        backup = write_backup(gs, installed, backup_dir)
    except OSError as error:
        raise ShortcutError(f"Nothing was changed: cannot write a backup: {error}") from error
    print(f"Backup: {backup}")

    expected = dict(installed.entries)
    for change in changes:
        if change.after:
            expected[managed_path(change.id)] = change.after
        else:
            del expected[managed_path(change.id)]

    try:
        # Release changed keys first so that shortcuts can swap bindings.
        for change in changes:
            if change.before and change.after and change.before.binding != change.after.binding:
                gs.set(f"{CUSTOM_SCHEMA}:{managed_path(change.id)}", "binding", "")
        for change in changes:
            if change.after:
                target = f"{CUSTOM_SCHEMA}:{managed_path(change.id)}"
                gs.set(target, "name", change.after.name)
                gs.set(target, "command", change.after.command)
                gs.set(target, "binding", change.after.binding)
        # Registering comes after the values, so GNOME never sees a partial entry.
        if list(expected) != list(installed.entries):
            gs.set(MEDIA_KEYS, CUSTOM_LIST, list(expected))
        for change in changes:
            if change.after is None:
                gs.reset(f"{CUSTOM_SCHEMA}:{managed_path(change.id)}")
        # gsettings can exit successfully without storing anything, for example
        # when there is no desktop session, so read the result back.
        if read_installed(gs).entries != expected:
            raise ShortcutError("GNOME did not store the changes; run this in your desktop session.")
    except ShortcutError as error:
        raise ShortcutError(f"{error}\nTo restore the previous state: sh {shlex.quote(str(backup))}") from error


# --- Commands ----------------------------------------------------------------


@dataclass(frozen=True)
class Context:
    gs: GSettings
    config_path: Path
    backup_dir: Path


def cmd_list(ctx: Context, args: argparse.Namespace) -> int:
    for s in load_config(ctx.config_path):
        state = "enabled" if s.enabled else "disabled"
        print(f"{s.id} ({state})\n  name:    {s.name}\n  binding: {s.binding}\n  command: {s.entry.command}")
    return 0


def cmd_status(ctx: Context, args: argparse.Namespace) -> int:
    shortcuts = load_config(ctx.config_path)
    installed = read_installed(ctx.gs)
    changes = {change.id: change for change in plan_apply(shortcuts, installed)}
    for s in shortcuts:
        change = changes.get(s.id)
        if change is None:
            print(f"{s.id}: {'installed' if s.enabled else 'disabled'}")
        elif change.before is None:
            print(f"{s.id}: not installed")
        elif change.after is None:
            print(f"{s.id}: disabled in bindings.toml but still installed")
        else:
            print(f"{s.id}: installed but different\n  {change}")
    orphans = installed.managed.keys() - {s.id for s in shortcuts}
    for id_ in sorted(orphans):
        print(f"{id_}: installed but no longer in bindings.toml (to delete it: remove {id_})")
    return 1 if changes or orphans else 0


def _report_problems(ctx: Context, shortcuts: list[Shortcut], installed: Installed) -> bool:
    problems = find_command_problems(shortcuts) + find_conflicts(shortcuts, installed, ctx.gs)
    for problem in problems:
        print(f"problem: {problem}", file=sys.stderr)
    return bool(problems)


def cmd_validate(ctx: Context, args: argparse.Namespace) -> int:
    shortcuts = load_config(ctx.config_path)
    if _report_problems(ctx, shortcuts, read_installed(ctx.gs)):
        return 1
    print(f"OK: {len(shortcuts)} shortcut(s) checked, no problems found.")
    return 0


def cmd_apply(ctx: Context, args: argparse.Namespace) -> int:
    shortcuts = load_config(ctx.config_path)
    installed = read_installed(ctx.gs)
    changes = plan_apply(shortcuts, installed)
    blocked = _report_problems(ctx, shortcuts, installed)
    if blocked and not args.dry_run:
        print(
            "Nothing was changed. Fix the problems above, or set enabled = false for those shortcuts.",
            file=sys.stderr,
        )
        return 1
    if not changes:
        print("Already up to date.")
    for change in changes:
        print(change)
    if args.dry_run:
        print("Dry run: nothing was changed.")
        if blocked:
            print("apply would refuse to run because of the problems above.", file=sys.stderr)
    elif changes:
        execute(ctx.gs, installed, changes, ctx.backup_dir)
        print(f"Applied {len(changes)} change(s).")
    return 1 if blocked else 0


def cmd_remove(ctx: Context, args: argparse.Namespace) -> int:
    installed = read_installed(ctx.gs)
    if args.id not in installed.managed:
        known = ", ".join(installed.managed) or "none"
        raise ShortcutError(f"No managed shortcut '{args.id}' is installed. Installed: {known}.")
    execute(ctx.gs, installed, plan_removal([args.id], installed), ctx.backup_dir)
    print(f"Removed {args.id}. If it is still enabled in bindings.toml, apply will add it again.")
    return 0


def cmd_uninstall(ctx: Context, args: argparse.Namespace) -> int:
    installed = read_installed(ctx.gs)
    if not installed.managed:
        print("No managed shortcuts are installed.")
        return 0
    changes = plan_removal(installed.managed, installed)
    execute(ctx.gs, installed, changes, ctx.backup_dir)
    print(f"Removed {len(changes)} managed shortcut(s): {', '.join(c.id for c in changes)}.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True, metavar="command")

    def add(name: str, handler, help_: str) -> argparse.ArgumentParser:
        command = commands.add_parser(name, help=help_, description=help_)
        command.set_defaults(handler=handler)
        return command

    add("list", cmd_list, "Display configured shortcuts.")
    add("status", cmd_status, "Compare configured shortcuts with installed ones.")
    add("validate", cmd_validate, "Check the configuration, commands and conflicts.")
    apply = add("apply", cmd_apply, "Register or update configured shortcuts.")
    apply.add_argument("--dry-run", action="store_true", help="show changes without making them")
    remove = add("remove", cmd_remove, "Unregister one managed shortcut.")
    remove.add_argument("id", help="shortcut ID from bindings.toml")
    add("uninstall", cmd_uninstall, "Unregister all managed shortcuts.")
    return parser


def main(argv: list[str] | None = None, ctx: Context | None = None) -> int:
    args = build_parser().parse_args(argv)
    ctx = ctx or Context(GSettings(), CONFIG_PATH, default_backup_dir())
    try:
        return args.handler(ctx, args)
    except ShortcutError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
