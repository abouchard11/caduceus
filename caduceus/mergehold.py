"""Merge hold: repositories where Hermes does not merge pull requests or push to main.

Alex, 2026-12-12: stop Hermes from merging pull requests in a repository of his. A
seat had merged a release that another agent was set to merge the same morning;
who merges there is decided outside Hermes.

The list is kept on this machine, in $CADUCEUS_HOME/merge-hold.txt: one owner/repo
per line, `#` starts a comment. No file, no hold. A file that exists but cannot be
read holds every repository.

Two places enforce it:

- The gh and git shims (caduceus/shim.py). `cad shim install` puts them first on
  PATH in every Hermes terminal and in the gateway. They see the arguments after the
  shell has expanded them, and ask git and gh what a command would do. This is the
  main check.
- The guard hook (guard.merge_hold_violation). It catches what never reaches gh or
  git by name: curl or a script calling the GitHub API, the real binary called by
  its full path, a PATH reset.

This stops an agent that means well, not one that is trying to get around it.
Nothing here stops a browser, or an agent editing merge-hold.txt.
"""
from __future__ import annotations

import re
from typing import FrozenSet, Iterable, Optional

from . import config

EVERYTHING = "*"
DEFAULT_BRANCHES = ("main", "master")

REASON = (
    "[caduceus merge-hold] BLOCKED: {what}. {repo} is on Alex's merge-hold list: Hermes "
    "does not merge pull requests or push to the default branch there; a Claude Code "
    "session merges. Do not try another route (another command, the API, the full path "
    "to gh or git). Leave the pull request open and ready, say in your task or reply "
    "that it is ready to merge, with the head commit, and stop.")


def holds() -> FrozenSet[str]:
    """Held repositories as lowercase owner/repo. EVERYTHING when the list is unreadable."""
    path = config.merge_hold_path()
    try:
        text = path.read_text()
    except FileNotFoundError:
        return frozenset()
    except (OSError, UnicodeDecodeError):
        return frozenset({EVERYTHING})
    found = set()
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip().lower()
        if line:
            found.add(line)
    return frozenset(found)


def is_held(slug: Optional[str], held: Iterable[str]) -> bool:
    held = frozenset(held)
    return EVERYTHING in held or (slug is not None and slug.lower() in held)


def mentions_held(text: str, held: Iterable[str]) -> bool:
    """True when `text` names a held repository anywhere (or everything is held)."""
    held = frozenset(held)
    if not held:
        return False
    if EVERYTHING in held:
        return True
    low = text.lower()
    return any(slug in low for slug in held)


_URL_TAIL = re.compile(r"([^/:\s]+)/([^/:\s]+?)(?:\.git)?/*$")


def slug_of(url: str) -> Optional[str]:
    """owner/repo from a remote URL or path: its last two parts, lowercase.

    https://github.com/O/R.git, git@github.com:O/R, ssh://git@host/O/R and a local
    /x/O/R.git all give o/r. Another host with the same owner/repo counts as the
    same repository, which errs on the side of holding.
    """
    url = url.strip().split("?", 1)[0].split("#", 1)[0]
    m = _URL_TAIL.search(url)
    return f"{m.group(1)}/{m.group(2)}".lower() if m else None


def reason(what: str, repo: str) -> str:
    return REASON.format(what=what, repo=repo)
