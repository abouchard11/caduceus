"""`cad shim install` and `cad shim status`: put the merge-hold shims first on Hermes's PATH.

Hermes starts commands in three ways, so the shim folder goes in three places:

1. $CADUCEUS_HOME/shims/{gh,git}: the shims (see shim.py).
2. Terminal commands run in a login shell, which rebuilds PATH from the user's
   profile (on macOS, path_helper puts /usr/bin first), so a PATH set on the gateway
   does not reach them. Hermes sources terminal.shell_init_files last, after the login
   profile. Every Hermes config (~/.hermes/config.yaml and each profile's) gets
   $CADUCEUS_HOME/hermes-path.sh at the end of that list, after Hermes's own defaults.
3. code_execution children inherit the gateway's PATH, from its launchd plist. The
   folder goes right after Hermes's own entries (those under ~/.hermes): Hermes compares
   only those to decide whether the plist is stale. launchd keeps the definition it
   loaded, so the gateway needs a bootout and bootstrap to pick it up.

stdlib only: the YAML edits are line edits on the `terminal:` block, checked by
reading the block back.
"""
from __future__ import annotations

import html
import os
import re
import shlex
import shutil
import stat
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple
from xml.sax.saxutils import escape

from . import config, mergehold
from .shim import GIT_FAST

HERMES_DEFAULT_INIT = ("~/.profile", "~/.bash_profile", "~/.bashrc")

_FIND_REAL = r"""real=
saved_ifs=$IFS
IFS=:
set -f
for d in $PATH; do
  case $d in ''|"$shim_dir") continue ;; esac
  if [ -f "$d/$name" ] && [ -x "$d/$name" ] && ! [ "$d/$name" -ef "$shim_dir/$name" ]; then
    real=$d/$name
    break
  fi
done
set +f
IFS=$saved_ifs
if [ -z "$real" ]; then
  echo "caduceus shim: no $name on PATH besides $shim_dir" >&2
  exit 127
fi
"""

_CHECK = r"""check() {
  "$py" -I -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); from caduceus.shim import main; sys.exit(main())' "$src" "$name" "$real" "$@"
}
check "$@" || {
  rc=$?
  [ "$rc" -ge 2 ] && echo "caduceus shim: the merge-hold check could not run (exit $rc); $name was not run. See: cad shim status" >&2
  exit "$rc"
}
exec "$real" "$@"
"""

_HEADER = """#!/bin/sh
# caduceus merge-hold shim for {name}, written by `cad shim install`. Reinstall, do not edit.
# Runs the real {name} after caduceus.shim checks what might merge or push (caduceus/shim.py).
shim_dir={shim_dir}
py={py}
src={src}
name={name}
"""

_GIT_FAST_PATH = """sub=
skip=
for a in "$@"; do
  if [ -n "$skip" ]; then skip=; continue; fi
  case $a in
    -C|-c|--git-dir|--work-tree|--namespace|--super-prefix|--config-env) skip=1 ;;
    -*) ;;
    *) sub=$a; break ;;
  esac
done
case $sub in
  ''|{fast}) exec "$real" "$@" ;;
esac
"""


def shim_dir() -> Path:
    return config.caduceus_home() / "shims"


def init_file() -> Path:
    return config.caduceus_home() / "hermes-path.sh"


def source_root() -> str:
    """The folder holding the caduceus package the shims import."""
    return str(Path(__file__).resolve().parent.parent)


def render(name: str, sdir: Path, py: str, src: str) -> str:
    head = _HEADER.format(name=name, shim_dir=shlex.quote(str(sdir)), py=shlex.quote(py),
                          src=shlex.quote(src))
    fast = _GIT_FAST_PATH.format(fast="|".join(GIT_FAST)) if name == "git" else ""
    return head + _FIND_REAL + fast + _CHECK


def init_script(sdir: Path) -> str:
    q = shlex.quote(str(sdir))
    return (
        "# Written by `cad shim install`: puts the caduceus merge-hold shims first on PATH.\n"
        "# Hermes sources this last for terminal commands (terminal.shell_init_files).\n"
        f"__cad_shims={q}\n"
        "__cad_rest=\n"
        "__cad_ifs=$IFS; IFS=:\n"
        "for __cad_p in $PATH; do\n"
        '  [ "$__cad_p" = "$__cad_shims" ] || __cad_rest="${__cad_rest:+$__cad_rest:}$__cad_p"\n'
        "done\n"
        'IFS=$__cad_ifs\n'
        'PATH="$__cad_shims${__cad_rest:+:$__cad_rest}"; export PATH\n'
        "unset __cad_shims __cad_rest __cad_ifs __cad_p\n")


# ------------------------------------------------------------- Hermes configs

def hermes_configs(home: Optional[Path] = None) -> List[Path]:
    home = home or config.hermes_home()
    found = [home / "config.yaml"] if (home / "config.yaml").exists() else []
    found += sorted((home / "profiles").glob("*/config.yaml"))
    return found


_TOP_KEY = re.compile(r"^[^\s#]")


def _terminal_block(lines: List[str]) -> Optional[Tuple[int, int]]:
    """(index of the `terminal:` line, index after its block), or None."""
    for i, line in enumerate(lines):
        if re.match(r"^terminal:\s*(#.*)?$", line):
            end = i + 1
            while end < len(lines) and not _TOP_KEY.match(lines[end]):
                end += 1
            return i, end
        if line.startswith("terminal:"):
            raise ValueError("terminal: is written inline; edit shell_init_files by hand")
    return None


def _unquote(item: str) -> str:
    item = item.split(" #", 1)[0].strip()
    if len(item) >= 2 and item[0] == item[-1] and item[0] in "'\"":
        item = item[1:-1]
    return item


def _init_files_at(lines: List[str], start: int, end: int):
    """(key line, item line indexes, items, child indent) of shell_init_files in the block."""
    indent = None
    for j in range(start + 1, end):
        if lines[j].strip() and not lines[j].lstrip().startswith("#"):
            indent = len(lines[j]) - len(lines[j].lstrip())
            break
    if indent is None:
        return None, [], [], "  "
    pad = " " * indent
    for j in range(start + 1, end):
        m = re.match(r"^" + pad + r"shell_init_files:\s*(.*)$", lines[j])
        if not m:
            continue
        value = m.group(1).split(" #", 1)[0].strip()
        if value.startswith("["):
            items = [_unquote(x) for x in value.strip("[]").split(",") if x.strip()]
            return j, [], items, pad
        idx, items = [], []
        k = j + 1
        while k < end:
            s = lines[k]
            if not s.strip() or s.lstrip().startswith("#"):
                k += 1
                continue
            mm = re.match(r"^(\s*)- (.*)$", s)
            if not mm or len(mm.group(1)) < indent:
                break
            idx.append(k)
            items.append(_unquote(mm.group(2)))
            k += 1
        return j, idx, items, pad
    return None, [], [], pad


def _auto_bashrc(lines: List[str], start: int, end: int) -> bool:
    for j in range(start + 1, end):
        m = re.match(r"^\s+auto_source_bashrc:\s*(\S+)", lines[j])
        if m:
            return m.group(1).lower() not in ("false", "no", "off", "0")
    return True


def read_init_files(text: str) -> Optional[List[str]]:
    """terminal.shell_init_files as written, or None when it is not set."""
    lines = text.splitlines()
    block = _terminal_block(lines)
    if not block:
        return None
    key, _, items, _ = _init_files_at(lines, *block)
    return items if key is not None else None


def ensure_init_files(text: str, entry: str) -> str:
    """`text` with `entry` last in terminal.shell_init_files, keeping what Hermes sourced before."""
    lines = text.splitlines()
    block = _terminal_block(lines)
    if block is None:
        new = ["terminal:", "  shell_init_files:"] + [f"  - {f}" for f in HERMES_DEFAULT_INIT]
        new.append(f"  - {entry}")
        body = text if text.endswith("\n") or not text else text + "\n"
        return body + "\n".join(new) + "\n"
    start, end = block
    key, idx, items, pad = _init_files_at(lines, start, end)
    if items and items[-1] == entry:
        return text
    if not items:  # unset or empty: Hermes sources its defaults (unless auto_source_bashrc is off)
        items = list(HERMES_DEFAULT_INIT) if _auto_bashrc(lines, start, end) else []
    items = [i for i in items if i != entry] + [entry]
    new = [f"{pad}shell_init_files:"] + [f"{pad}- {i}" for i in items]
    if key is None:
        lines[start + 1:start + 1] = new
    else:
        drop = {key, *idx}
        first = key
        lines = [ln for k, ln in enumerate(lines) if k not in drop]
        lines[first:first] = new
    out = "\n".join(lines) + ("\n" if text.endswith("\n") else "")
    if read_init_files(out) != items:
        raise ValueError("could not place shell_init_files; edit it by hand")
    return out


# --------------------------------------------------------------- gateway plist

def gateway_plist() -> Path:
    return Path(os.environ.get("CADUCEUS_GATEWAY_PLIST",
                               str(Path.home() / "Library/LaunchAgents/ai.hermes.gateway.plist")))


_PLIST_PATH = re.compile(r"(<key>PATH</key>\s*<string>)([^<]*)(</string>)")


def plist_path_entries(text: str) -> Optional[List[str]]:
    m = _PLIST_PATH.search(text)
    return [e for e in html.unescape(m.group(2)).split(":") if e] if m else None


def _has_tool(d: str) -> bool:
    return any(os.access(os.path.join(d, b), os.X_OK) for b in ("git", "gh"))


def place_in_path(entries: List[str], sdir: str, hermes_home: str) -> List[str]:
    """`sdir` after the leading entries under hermes_home, and before any git or gh."""
    rest = [e for e in entries if e != sdir]
    at = 0
    while at < len(rest) and rest[at].startswith(hermes_home.rstrip("/") + "/") \
            and not _has_tool(rest[at]):
        at += 1
    return rest[:at] + [sdir] + rest[at:]


def ensure_plist_path(text: str, sdir: str, hermes_home: str) -> str:
    m = _PLIST_PATH.search(text)
    if not m:
        raise ValueError("no PATH in the gateway plist")
    entries = plist_path_entries(text) or []
    placed = place_in_path(entries, sdir, hermes_home)
    if placed == entries:
        return text
    return text[:m.start(2)] + escape(":".join(placed)) + text[m.end(2):]


def shims_first(entries: List[str], sdir: str) -> bool:
    """True when sdir comes before every other folder holding git or gh."""
    for e in entries:
        if e == sdir:
            return True
        if _has_tool(e):
            return False
    return False


# ------------------------------------------------------------- install/status

def _backup(path: Path) -> Path:
    b = path.with_name(path.name + f".bak.caduceus-{time.strftime('%Y%m%d_%H%M%S')}")
    shutil.copy2(path, b)
    return b


def _write(path: Path, text: str, mode: Optional[int] = None) -> None:
    """Replace `path` in one step. Without `mode` it keeps the permissions it has: a Hermes
    config can hold API keys, so it must not come back readable by others."""
    path = path.resolve()  # a symlinked config stays a symlink
    if mode is None:
        mode = stat.S_IMODE(path.stat().st_mode)
    tmp = path.with_name(path.name + ".tmp-caduceus")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
        f.write(text)
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def install(write: bool, py: Optional[str] = None, plist: Optional[Path] = None) -> List[str]:
    """Make (or, without write, describe) every change; returns one line per change."""
    py = py or sys.executable
    sdir, src = shim_dir(), source_root()
    done: List[str] = []
    if write:
        sdir.mkdir(parents=True, exist_ok=True)
    for name in ("git", "gh"):
        path, want = sdir / name, render(name, sdir, py, src)
        if not path.exists() or path.read_text() != want:
            done.append(f"write {path}")
            if write:
                _write(path, want, 0o755)
    ini, want = init_file(), init_script(sdir)
    if not ini.exists() or ini.read_text() != want:
        done.append(f"write {ini}")
        if write:
            _write(ini, want, 0o644)
    for cfg in hermes_configs():
        text = cfg.read_text()
        try:
            new = ensure_init_files(text, str(ini))
        except ValueError as e:
            done.append(f"SKIP {cfg}: {e}")
            continue
        if new != text:
            done.append(f"add {ini.name} to terminal.shell_init_files in {cfg}")
            if write:
                _backup(cfg)
                _write(cfg, new)
    plist = plist or gateway_plist()
    if plist.exists():
        text = plist.read_text()
        new = ensure_plist_path(text, str(sdir), str(config.hermes_home()))
        if new != text:
            done.append(f"put {sdir} in the gateway PATH ({plist}); then bootout and "
                        "bootstrap the gateway while it is idle")
            if write:
                _backup(plist)
                _write(plist, new)
    return done


def status(py: Optional[str] = None, plist: Optional[Path] = None) -> List[Tuple[bool, str]]:
    """(ok, line) for every place the shims must be."""
    rows: List[Tuple[bool, str]] = []
    held = mergehold.holds()
    rows.append((True, f"merge-hold list: {', '.join(sorted(held)) if held else 'empty (shims let everything through)'}"))
    sdir = shim_dir()
    for name in ("git", "gh"):
        path = sdir / name
        if not path.exists():
            rows.append((False, f"{path} missing: run cad shim install --write"))
            continue
        text = path.read_text()
        m = re.search(r"^py=(.*)$", text, re.M)
        pyp = shlex.split(m.group(1))[0] if m else ""
        m = re.search(r"^src=(.*)$", text, re.M)
        srcp = shlex.split(m.group(1))[0] if m else ""
        if not (os.access(path, os.X_OK) and os.access(pyp, os.X_OK)):
            rows.append((False, f"{path} broken: python {pyp or '?'} missing or not executable"))
        elif not (Path(srcp) / "caduceus" / "shim.py").is_file():
            rows.append((False, f"{path} broken: no caduceus/shim.py under {srcp or '?'}; every "
                                f"{name} command it checks fails until cad shim install --write runs again"))
        else:
            rows.append((True, f"{path} (caduceus from {srcp})"))
    ini = init_file()
    rows.append((ini.exists(), f"{ini}" + ("" if ini.exists() else " missing")))
    for cfg in hermes_configs():
        try:
            items = read_init_files(cfg.read_text()) or []
        except ValueError as e:
            rows.append((False, f"{cfg}: {e}"))
            continue
        ok = bool(items) and items[-1] == str(ini)
        rows.append((ok, f"{cfg}: " + ("terminal sources the shims last" if ok
                                         else "terminal.shell_init_files does not end with it")))
    plist = plist or gateway_plist()
    if plist.exists():
        entries = plist_path_entries(plist.read_text()) or []
        ok = shims_first(entries, str(sdir))
        rows.append((ok, f"{plist}: " + ("shims before git and gh in PATH" if ok
                                           else "PATH reaches git or gh before the shims")))
    else:
        rows.append((False, f"{plist} not found: code_execution is not covered"))
    return rows
