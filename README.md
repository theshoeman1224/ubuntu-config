# ubuntu-config

Personal Ubuntu desktop configuration, kept in Git. It currently manages custom
GNOME keyboard shortcuts through GNOME's own GSettings. Nothing runs in the
background, and nothing changes on your system until you run `apply`.

## Current shortcuts

| Shortcut | ID | Action |
|---|---|---|
| Super + T | `terminal` | Launch Ghostty |
| Super + C | `chatgpt` | Open <https://chatgpt.com> in a new Firefox window |

## Repository structure

```text
ubuntu-config/
├── shortcuts/
│   ├── bindings.toml       Shortcut definitions; the only file you normally edit
│   ├── manage.py           Command-line tool that applies them
│   └── scripts/            Your own scripts for shortcuts to run (empty for now)
├── tests/
│   └── test_shortcuts.py
└── README.md
```

## Prerequisites

- Ubuntu with GNOME (developed on Ubuntu 26.04, GNOME 50, Wayland)
- Python 3.11 or later; no additional packages
- The programs your shortcuts launch, currently Ghostty and Firefox

## Applying shortcuts

Clone the repository, then run these from its root, as your normal user (not with
`sudo`) and inside your desktop session:

```bash
python3 shortcuts/manage.py validate
python3 shortcuts/manage.py apply --dry-run
python3 shortcuts/manage.py apply
```

Shortcuts normally work immediately, without logging out.

## Unapplying shortcuts

To unregister everything this repository installed:

```bash
python3 shortcuts/manage.py uninstall
```

To unregister a single shortcut, use its ID:

```bash
python3 shortcuts/manage.py remove chatgpt
```

Neither command edits `bindings.toml`, so the next `apply` adds the shortcuts back.
To keep one off, also set `enabled = false` for it. Shortcuts you created yourself
in GNOME Settings are not affected.

## All commands

| Command | Effect | Changes settings |
|---|---|---|
| `list` | Display configured shortcuts | No |
| `status` | Compare configured shortcuts with installed ones | No |
| `validate` | Check the configuration, commands and conflicts | No |
| `apply --dry-run` | Preview what `apply` would do | No |
| `apply` | Register or update configured shortcuts | Yes |
| `remove <id>` | Unregister one managed shortcut | Yes |
| `uninstall` | Unregister all managed shortcuts | Yes |

Exit codes: `0` means success, `1` means that `status` found differences or that
`validate` or `apply` found problems, and `2` means an error.

## Changing shortcuts

Edit `shortcuts/bindings.toml`, then run `apply`. No Python changes are needed.

**Add:** create a table with a new ID.

```toml
[shortcuts.files]
name = "Downloads"
binding = "<Super>j"
command = ["nautilus", "Downloads"]
enabled = true
```

- **ID** (`files` here): lowercase letters, digits and hyphens. Keep it stable,
  because it identifies the installed shortcut.
- **`binding`**: modifiers in angle brackets, then a key name. Modifiers include
  `<Super>`, `<Control>`, `<Alt>` and `<Shift>`. Special keys have names such as
  `Return`, `space`, `Left` or `F5`.
- **`command`**: the program and each argument as separate strings. No shell is
  involved, so pipes, `~` in arguments and `$VARIABLES` do not work. Put that kind
  of logic in an executable file in `shortcuts/scripts/` and use
  `["scripts/my-script.sh"]`. Commands start in your home directory.
- **`enabled`**: optional, `true` by default.

**Modify:** edit any field except the ID.

**Disable:** set `enabled = false`. `apply` then unregisters the shortcut.

**Remove:** delete its table and run `remove <id>`. `apply` never removes a shortcut
just because its table is gone; `status` lists such leftovers. To rename an ID,
run `remove <old-id>` and then `apply`.

## Conflict handling

`validate` and `apply` compare each enabled shortcut with:

- GNOME's window manager, shell and media key shortcuts
- IBus input method hotkeys
- GNOME Shell extensions whose settings are installed system-wide
- other custom shortcuts, including those created in GNOME Settings

If any enabled shortcut has a conflict or its program is missing, `apply` reports
it and changes nothing at all. Pick another binding, free the key in **Settings >
Keyboard > View and Customize Shortcuts**, or set `enabled = false`.

Shortcuts you created yourself are never changed. The tool only touches entries
whose GSettings path starts with `ubuntu-config-`.

## Backup and recovery

Before every change, all custom keyboard shortcuts are saved, including the ones
this repository does not manage. Each backup is a small shell script in
`~/.local/state/ubuntu-config/backups/` (or under `$XDG_STATE_HOME` if set), and
its path is printed. To restore one:

```bash
sh ~/.local/state/ubuntu-config/backups/shortcuts-<timestamp>.sh
```

This brings back the exact list from that moment, so custom shortcuts added later
are unregistered. Old backups are not deleted automatically.

To undo only this repository's changes, see
[Unapplying shortcuts](#unapplying-shortcuts).

## Tests

```bash
python3 -m unittest discover tests
```

The tests never touch your real settings. Most use an in-memory fake. The rest run
the real `gsettings` program against a temporary file, and are skipped where GNOME
is not installed.

## Known limitations

- Conflicts are not detected for extensions that keep their settings schema in
  their own folder (common for those from extensions.gnome.org), for shortcuts
  inside applications, or for keys hard-coded in GNOME. An installed but disabled
  extension can cause a false conflict.
- Bindings are compared by key name. Two names for the same physical key, such as
  `Above_Tab` and `grave`, are not recognized as equal, and a misspelled key name
  is not detected.
- Programs are looked up using your terminal's `PATH`, which can differ from the
  one GNOME uses. If a shortcut does nothing, use the program's absolute path.
- Scripts are registered by absolute path. After moving the repository, run
  `apply` again.
- A global shortcut takes precedence over the same keys inside applications.

## Possible future expansion

Each area can get its own top-level folder next to `shortcuts/`, for example
`appearance/`, `extensions/` or `packages/`. Code should be shared between them only
once two of them need the same thing.
