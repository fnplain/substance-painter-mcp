#!/usr/bin/env python3
"""Install the bridge plugin into Substance 3D Painter's user plugin folder.

Painter runs on Windows, macOS and Linux and keeps user plugins under the
Documents directory on all three. On Windows that directory is frequently
redirected (OneDrive, or a moved Documents folder), so the real location is
read from the shell folder registry rather than assumed to be ~/Documents.

Usage:
    python scripts/install_plugin.py            # copy the plugin
    python scripts/install_plugin.py --link     # symlink instead (for development)
    python scripts/install_plugin.py --uninstall
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
from pathlib import Path

PLUGIN_NAME = "substance_painter_mcp_bridge"
REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_SOURCE = REPO_ROOT / "painter_plugin" / PLUGIN_NAME

PAINTER_DIR_NAME = "Adobe Substance 3D Painter"


def windows_documents_dir() -> Path | None:
    """Resolve the real Documents folder, honouring OneDrive/folder redirection."""
    try:
        import winreg
    except ImportError:
        return None

    key_path = r"Software\Microsoft\Windows\CurrentVersion\Explorer\Shell Folders"
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path) as key:
            value, _ = winreg.QueryValueEx(key, "Personal")
        return Path(os.path.expandvars(value))
    except OSError:
        return None


def candidate_documents_dirs() -> list[Path]:
    home = Path.home()
    candidates: list[Path] = []

    if sys.platform == "win32":
        resolved = windows_documents_dir()
        if resolved:
            candidates.append(resolved)
        candidates.append(home / "OneDrive" / "Documents")

    candidates.append(home / "Documents")
    return candidates


def find_plugins_dir(subdir: str = "plugins") -> Path:
    """Locate Painter's user plugin folder, preferring one that already exists.

    ``subdir`` selects between Painter's two module directories:

    * ``plugins`` - optional components, discovered but started only when the
      user ticks them under Python > Plugins. Painter remembers the choice.
    * ``startup`` - always loaded at application startup, no UI step.
    """
    checked: list[Path] = []
    for documents in candidate_documents_dirs():
        painter_dir = documents / "Adobe" / PAINTER_DIR_NAME
        target = painter_dir / "python" / subdir
        checked.append(target)
        if target.is_dir():
            return target
        if painter_dir.is_dir():
            # Painter's data folder exists but has never loaded a plugin.
            target.mkdir(parents=True, exist_ok=True)
            return target

    raise SystemExit(
        "Could not find Substance 3D Painter's user plugin folder. Checked:\n  "
        + "\n  ".join(str(p) for p in checked)
        + "\n\nLaunch Painter once so it creates its data folder, or pass "
        "--plugins-dir with the correct path."
    )


def remove_existing(target: Path) -> None:
    if target.is_symlink() or target.is_file():
        target.unlink()
    elif target.is_dir():
        shutil.rmtree(target)


def install(plugins_dir: Path, link: bool) -> None:
    if not PLUGIN_SOURCE.is_dir():
        raise SystemExit(f"Plugin source not found: {PLUGIN_SOURCE}")

    target = plugins_dir / PLUGIN_NAME
    remove_existing(target)

    if link:
        try:
            target.symlink_to(PLUGIN_SOURCE, target_is_directory=True)
        except OSError as exc:
            raise SystemExit(
                f"Could not create a symlink ({exc}). On Windows this needs Developer "
                "Mode or an elevated shell - re-run without --link to copy instead."
            ) from exc
        print(f"Linked {target} -> {PLUGIN_SOURCE}")
    else:
        shutil.copytree(PLUGIN_SOURCE, target, ignore=shutil.ignore_patterns("__pycache__"))
        print(f"Copied plugin to {target}")

    if plugins_dir.name == "startup":
        print(
            "\nInstalled as a startup module - it loads automatically.\n"
            "Restart Substance Painter, then check the log for:\n"
            "  [substance-painter-mcp] listening on 127.0.0.1:60043"
        )
    else:
        print(
            "\nNext, in Substance Painter:\n"
            "  1. Python > Reload Plugins Folder\n"
            f"  2. Python > Plugins > tick '{PLUGIN_NAME}'   <- required, plugins are\n"
            "     optional components and do not start until enabled once\n"
            "  3. The log should show:\n"
            "     [substance-painter-mcp] listening on 127.0.0.1:60043"
        )


def uninstall(plugins_dir: Path) -> None:
    target = plugins_dir / PLUGIN_NAME
    if not (target.exists() or target.is_symlink()):
        print(f"Nothing installed at {target}")
        return
    remove_existing(target)
    print(f"Removed {target}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--link",
        action="store_true",
        help="symlink the plugin instead of copying, so edits apply on reload",
    )
    parser.add_argument("--uninstall", action="store_true", help="remove the installed plugin")
    parser.add_argument(
        "--startup",
        action="store_true",
        help="install into Painter's startup/ folder so it loads automatically, "
        "instead of plugins/ where it must be enabled once from the Python menu",
    )
    parser.add_argument(
        "--plugins-dir",
        type=Path,
        help="override Painter's plugin folder location",
    )
    args = parser.parse_args()

    plugins_dir = args.plugins_dir or find_plugins_dir("startup" if args.startup else "plugins")
    plugins_dir.mkdir(parents=True, exist_ok=True)

    if args.uninstall:
        uninstall(plugins_dir)
    else:
        install(plugins_dir, args.link)


if __name__ == "__main__":
    main()
