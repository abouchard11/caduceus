"""Destructive-command guard + two-person rule.

Wired into Hermes as a blocking pre_tool_call shell hook (fail_closed on the
terminal toolset). Pattern authorship is original; the *pattern* (guard hook +
peer approval for risky ops) follows the well-known dcg/slb approach.

Severity model:
  CRITICAL -> always blocked. No override. (rm -rf /, mkfs, fork bombs...)
  HIGH     -> blocked unless a valid two-person approval token exists.
  WARN     -> allowed, logged, reason annotated.

Third-party repositories (CRITICAL, not a pattern): a push, or a GitHub write
through `gh` or the REST API, aimed at a repository the operator does not own
is blocked. See `third_party_violation`.

Merge hold (CRITICAL, not a pattern): merging a pull request, or pushing to
the default branch, in a repository listed in $CADUCEUS_HOME/merge-hold.txt
is blocked. See `merge_hold_violation`.

Two-person rule: `cad approve grant -- <command>` writes a short-TTL token
bound to the normalized command hash. The second "person" should be a human
or a DIFFERENT model family seat (FINISHER reviews FORGE's request).
"""
from __future__ import annotations

import contextvars
import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from . import config
from . import budgets

TOKEN_TTL_SECONDS = 15 * 60

@dataclass(frozen=True)
class Rule:
    severity: str      # CRITICAL | HIGH | WARN
    name: str
    pattern: re.Pattern
    why: str


def _r(sev: str, name: str, rx: str, why: str) -> Rule:
    return Rule(sev, name, re.compile(rx, re.IGNORECASE), why)


RULES: List[Rule] = [
    # ------------------------------------------------ CRITICAL: no override
    _r("CRITICAL", "rm-root",
       r"\brm\b[^|;&]*\s(-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r)[a-z]*\s+(/|/\*|~|\$home\b|\.\.)(\s|$|/\*)",
       "recursive force-delete of root/home/parent"),
    _r("CRITICAL", "mkfs", r"\bmkfs(\.| )", "filesystem format"),
    _r("CRITICAL", "dd-device", r"\bdd\b[^|;&]*\bof=/dev/", "raw write to device"),
    _r("CRITICAL", "diskutil-erase", r"\bdiskutil\b.*\berase", "disk erase"),
    _r("CRITICAL", "fork-bomb", r":\s*\(\s*\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;", "fork bomb"),
    _r("CRITICAL", "chmod-root", r"\bchmod\b\s+(-[a-z]*r[a-z]*\s+)?[0-7]{3,4}\s+/(\s|$)", "permission bomb on /"),
    _r("CRITICAL", "shutdown", r"\b(shutdown|reboot|halt)\b(\s|$)", "host shutdown/reboot"),
    _r("CRITICAL", "hist-wipe", r"\b(history\s+-c|rm\b.*\.(bash|zsh)_history)", "history tampering"),
    _r("CRITICAL", "ssh-keys", r"\brm\b[^|;&]*(~|\$home)?/?\.ssh\b", "deleting ssh keys"),

    # ------------------------------------------------ HIGH: two-person token
    _r("HIGH", "rm-recursive",
       r"\brm\b[^|;&]*\s(-[a-z]*r[a-z]*f|-[a-z]*f[a-z]*r|-[a-z]*r)[a-z]*\s+\S",
       "recursive delete"),
    _r("HIGH", "git-reset-hard", r"\bgit\b[^|;&]*\breset\b[^|;&]*--hard", "discards uncommitted work"),
    _r("HIGH", "git-clean", r"\bgit\b[^|;&]*\bclean\b[^|;&]*-[a-z]*f", "deletes untracked files"),
    _r("HIGH", "git-force-push",
       r"\bgit\b[^|;&]*\bpush\b[^|;&]*(--force(?!-with-lease)|\s-f\b)",
       "force push rewrites remote history"),
    _r("HIGH", "git-branch-D", r"\bgit\b[^|;&]*\bbranch\b[^|;&]*\s-D\s", "force-deletes branch"),
    _r("HIGH", "drop-table", r"\b(drop\s+(table|database|schema)|truncate\s+table)\b", "destructive SQL"),
    _r("HIGH", "curl-pipe-sh",
       r"\b(curl|wget)\b[^|;&]*\|\s*(sudo\s+)?(ba|z|da)?sh\b",
       "piping the internet into a shell"),
    _r("HIGH", "launchctl", r"\blaunchctl\b\s+(bootout|unload|remove)\b", "removing launch daemons"),
    _r("HIGH", "kill-broad", r"\b(kill\s+-9\s+-1|killall\s+-9?\s*\S+)", "broad process kill"),
    _r("HIGH", "sudo-rm", r"\bsudo\b[^|;&]*\brm\b", "privileged delete"),
    _r("HIGH", "crontab-wipe", r"\bcrontab\s+-r\b", "wipes crontab"),

    # ------------------------------------------------ WARN: allow + log
    _r("WARN", "pip-system", r"\bpip3?\s+install\b(?![^|;&]*--user)", "system-level package install"),
    _r("WARN", "chmod-777", r"\bchmod\b[^|;&]*777", "world-writable permissions"),
    _r("WARN", "env-dump", r"\b(printenv|env)\b\s*($|\|)", "environment dump may expose secrets"),
]

SEVERITY_RANK = {"CRITICAL": 3, "HIGH": 2, "WARN": 1}


def normalize_command(cmd: str) -> str:
    return re.sub(r"\s+", " ", cmd.strip())


def command_hash(cmd: str) -> str:
    return hashlib.sha256(normalize_command(cmd).encode()).hexdigest()[:16]


def evaluate(cmd: str, cwd: Optional[str] = None) -> Optional[Rule]:
    """Return the highest-severity matching rule, or None.

    `cwd` is the directory the command starts in (the hook payload carries it);
    the third-party rule needs it to read a clone's remotes.
    """
    best: Optional[Rule] = None
    for rule in RULES:
        if rule.pattern.search(cmd):
            if best is None or SEVERITY_RANK[rule.severity] > SEVERITY_RANK[best.severity]:
                best = rule
    if best is None or best.severity != "CRITICAL":
        if third_party_violation(cmd, cwd):
            best = THIRD_PARTY
        elif merge_hold_violation(cmd, cwd):
            best = MERGE_HOLD
    return best


# ------------------------------------------------- third-party repositories
#
# Alex, 2026-10-08: "I do not want Hermes touching stuff like this."
#
# On 2026-09-25 a seat squashed and force-pushed the branch behind his pull
# request in typescript-eslint, and a Hermes session commented on that pull
# request asking for review. The push used --force-with-lease, which the
# git-force-push rule exempts on purpose, so nothing here saw it. Other agents
# added to the same thread, and a maintainer closed the replacement pull
# request as an AI-policy violation on 2026-10-07.
#
# What is blocked: `git push`, and writes through `gh` or the GitHub REST API,
# when the target is a repository he does not own. A fork of his counts as
# third-party when the same clone has a remote for somebody else's repository
# of the same name: pushing to that fork is how an upstream pull request
# changes. Reading is never blocked, and neither is local work in a clone.
#
# Not covered: `gh api graphql` mutations, pushes by SSH host alias, and
# anything done in a browser. This stops an agent that means well, not one
# that is trying to get around it.

OWN_GITHUB_OWNERS = ("abouchard11",)

THIRD_PARTY = _r("CRITICAL", "third-party-repo", r"(?!)",
                 "it writes to a GitHub repository Alex does not own")

# Words that may stand before a command at the start of a segment: `then gh ...`, `! gh ...`.
_KEYWORDS = r"(?:(?:if|then|else|elif|do|while|until|time)\s+|[!{(]\s*)*"
# gh takes [HOST/]OWNER/REPO and URLs; an owner has no dot, so a dotted first part is a host.
_HOST = r"(?:(?:https?|ssh)://(?:git@)?)?(?:[\w-]+(?:\.[\w-]+)+/|git@[\w.-]+:)?"
_GIT_GLOBAL_OPTS = r"(?:\s+(?:-C\s+(?:'[^']*'|\"[^\"]*\"|\S+)|-c\s+\S+|--[\w-]+(?:=\S+)?))*"
_GIT_PUSH = re.compile(r"\bgit(?P<pre>" + _GIT_GLOBAL_OPTS + r")\s+push\b(?P<post>.*)", re.S)
_GIT_C = re.compile(r"\s-C\s+(?P<path>'[^']*'|\"[^\"]*\"|\S+)")
_CD = re.compile(r"^" + _KEYWORDS + r"(?:builtin\s+)?(?:cd|pushd)\s+(?:--\s+)?(?P<path>'[^']*'|\"[^\"]*\"|\S+)")
_POPD = re.compile(r"^" + _KEYWORDS + r"popd\b")
_GH_WRITE = re.compile(
    r"\bgh\s+(?:pr\s+(?:create|comment|edit|close|reopen|ready|review|merge|update-branch|lock|unlock)"
    r"|issue\s+(?:create|comment|edit|close|reopen|delete|lock|unlock|pin|unpin|transfer|develop)"
    r"|release\s+(?:create|edit|delete|upload))\b")
_GH_API = re.compile(r"\bgh\s+api\b")
_WRITE_METHOD = re.compile(r"(?:\s-X\s*|--(?:method|request)[=\s]+)['\"]?(?:POST|PATCH|PUT|DELETE)\b", re.I)
_READ_METHOD = re.compile(r"(?:\s-X\s*|--(?:method|request)[=\s]+)['\"]?(?:GET|HEAD)\b", re.I)
_GH_FIELD = re.compile(r"\s(?:-f|-F|--field|--raw-field|--input)\b")
_CURL_BODY = re.compile(r"\s(?:-d|--data(?:-raw|-binary|-urlencode)?|--json|-F|--form|-T|--upload-file)\b")
_REPO_FLAG = re.compile(
    r"(?:\s-R\s*|--repo[=\s]+|\bGH_REPO=)['\"]?" + _HOST + r"(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)")
_GITHUB_URL = re.compile(
    r"(?<!api\.)github\.com[/:](?P<owner>[\w.-]+)/(?P<repo>[\w.-]+?)(?:\.git)?(?=$|[/\s'\"#?])", re.I)
_API_REPO = re.compile(r"(?:^|[\s'\"/])repos/(?P<owner>[\w.{}:-]+)/(?P<repo>[\w.{}:-]+)")
_PUSH_VALUE_FLAGS = {"-o", "--push-option", "--repo", "--receive-pack", "--exec"}


def _owned(owner: str) -> bool:
    return owner.lower() in OWN_GITHUB_OWNERS


def _segments(cmd: str) -> List[Tuple[str, int]]:
    """Split on && || ; | and newlines, outside quotes. Each segment comes with
    the subshell depth it starts at, so a `cd` inside ( ... ) can be scoped."""
    out: List[Tuple[str, int]] = []
    buf: List[str] = []
    quote, depth, seg_depth, started, i = None, 0, 0, False, 0

    def flush():
        nonlocal started
        text = "".join(buf).strip().lstrip("{ ").strip()
        if text:
            out.append((text, seg_depth))
        buf.clear()
        started = False

    while i < len(cmd):
        ch = cmd[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
        elif ch in "'\"":
            quote = ch
            if not started:
                seg_depth, started = depth, True
            buf.append(ch)
        elif ch in "()":
            depth = depth + 1 if ch == "(" else max(0, depth - 1)
            if started:
                buf.append(ch)          # $( ... ) or a call: keep the text whole
        elif cmd.startswith(("&&", "||"), i):
            flush()
            i += 1
        elif ch in ";|\n":
            flush()
        else:
            if not started and not ch.isspace():
                seg_depth, started = depth, True
            buf.append(ch)
        i += 1
    flush()
    return out


def _walk(cmd: str, start: Optional[str]):
    """Follow `cd` through `cmd`. Returns (steps, final, moved): each step is a
    (segment, directory it runs in); `final` is where the top-level shell ends
    up; `moved` says whether a top-level cd happened at all."""
    stack: List[Optional[str]] = [start]
    steps: List[Tuple[str, Optional[str]]] = []
    moved = False
    for seg, depth in _segments(cmd):
        del stack[depth + 1:]
        while len(stack) <= depth:
            stack.append(stack[-1])
        went = _CD.match(seg)
        if went or _POPD.match(seg):
            stack[-1] = _path(stack[-1], went.group("path")) if went else None
            moved = moved or depth == 0
            continue
        steps.append((seg, stack[-1]))
    return steps, stack[0], moved


def _path(base: Optional[str], raw: str) -> Optional[str]:
    raw = os.path.expanduser(raw.strip("'\""))
    if raw == "-":
        return None
    if os.path.isabs(raw):
        return raw
    return os.path.join(base, raw) if base else None


def _remotes(directory: Optional[str]) -> Dict[str, Tuple[str, str]]:
    """GitHub remotes of the clone at `directory`: name -> (owner, repo)."""
    if not directory or not os.path.isdir(directory):
        return {}
    try:
        res = subprocess.run(["git", "-C", directory, "remote", "-v"],
                             capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return {}
    found: Dict[str, Tuple[str, str]] = {}
    for line in res.stdout.splitlines() if res.returncode == 0 else []:
        parts = line.split()
        if len(parts) < 2 or parts[0] in found:
            continue
        m = _GITHUB_URL.search(parts[1])
        if m:
            found[parts[0]] = (m.group("owner"), m.group("repo"))
    return found


def _foreign_repo_names(remotes: Dict[str, Tuple[str, str]]) -> set:
    return {repo.lower() for owner, repo in remotes.values() if not _owned(owner)}


def _push_hits_third_party(seg: str, cur: Optional[str]) -> bool:
    m = _GIT_PUSH.search(seg)
    if not m:
        return False
    c = _GIT_C.search(m.group("pre"))
    directory = _path(cur, c.group("path")) if c else cur
    try:
        tokens = shlex.split(m.group("post"))
    except ValueError:
        tokens = m.group("post").split()
    positional, skip = [], False
    for tok in tokens:
        if skip:
            skip = False
        elif tok in _PUSH_VALUE_FLAGS:
            skip = True
        elif not tok.startswith("-"):
            positional.append(tok)
    target = positional[0] if positional else None
    remotes = _remotes(directory)
    foreign = _foreign_repo_names(remotes)
    url = _GITHUB_URL.search(target) if target else None
    if url:
        return not _owned(url.group("owner")) or url.group("repo").lower() in foreign
    if not foreign:
        return False
    if target is None:
        return True     # a bare push in a clone with somebody else's remote: name the remote
    if target not in remotes:
        return False
    owner, repo = remotes[target]
    return not _owned(owner) or repo.lower() in foreign


def _gh_hits_third_party(seg: str, cur: Optional[str]) -> bool:
    is_api = bool(_GH_API.search(seg)) and bool(
        _WRITE_METHOD.search(seg) or (_GH_FIELD.search(seg) and not _READ_METHOD.search(seg)))
    is_verb = bool(_GH_WRITE.search(seg))
    if not (is_api or is_verb):
        return False
    named = _REPO_FLAG.search(seg)
    if not named and is_api:
        named = _API_REPO.search(seg)
        if named is None:
            return False        # not a repository endpoint
        if re.search(r"[{:]", named.group("owner")):
            named = None        # {owner}/{repo}: gh fills it in from the clone
    if not named and is_verb:
        named = _GITHUB_URL.search(seg)
    if named:
        return not _owned(named.group("owner"))
    return bool(_foreign_repo_names(_remotes(cur)))


def _curl_hits_third_party(seg: str) -> bool:
    if not re.search(r"\bcurl\b", seg) or "api.github.com" not in seg:
        return False
    if not (_WRITE_METHOD.search(seg) or _CURL_BODY.search(seg)):
        return False
    named = _API_REPO.search(seg)
    return bool(named) and not _owned(named.group("owner"))


def third_party_violation(cmd: str, cwd: Optional[str] = None) -> bool:
    """True when `cmd` pushes to, or writes through GitHub to, a repository
    the operator does not own. Follows `cd` through the command."""
    try:
        start = cwd if cwd and os.path.isabs(cwd) else None
        for seg, cur in _walk(cmd, start)[0]:
            if (_gh_hits_third_party(seg, cur) or _push_hits_third_party(seg, cur)
                    or _curl_hits_third_party(seg)):
                return True
        return False
    except Exception as exc:    # a parsing bug must not take every seat's shell down
        _log({"action": "error", "rule": "third-party-repo", "error": repr(exc)[:200]})
        return False


# ------------------------------------------------------------- merge hold
#
# Alex, 2026-12-12: stop Hermes from merging pull requests in a repository of
# his. A seat had merged a release that another agent was set to merge the same
# morning; who merges there is decided outside Hermes.
#
# The repositories are listed on this machine, in $CADUCEUS_HOME/merge-hold.txt
# (one owner/repo per line, # starts a comment). No file, no hold.
#
# What is blocked, for a held repository: `gh pr merge` (including --auto), a
# REST merge (PUT .../pulls/<n>/merge, POST .../merges) through `gh api`, curl
# or a script, and a `git push` that can update main or master: by refspec,
# HEAD, a matching or wildcard refspec, --all, --mirror or a mirror remote, or a
# push with no refspec when the clone's config sends it there: the remote is
# picked the way git picks it (pushRemote, pushDefault, the branch's remote,
# origin) and judged by its push URL; the destination by remote.<r>.push or
# push.default. A GraphQL merge, auto-merge or merge-queue mutation sent through
# `gh api graphql` or to api.github.com/graphql is blocked whatever the
# repository, because a node id does not say which repository it belongs to.
# Reading is never blocked, and neither is opening, editing, commenting on or
# marking a pull request ready, nor a dry-run push or --help.
#
# The line is read the way the shell reads it. Comments and redirections are
# not arguments. A branch the line switches to first (git switch/checkout,
# gh pr checkout) is the one a later push in it uses. `then`, `!`, `timeout 60`
# and the like may stand before a command. gh's choice of repository is
# followed: --repo [HOST/]OWNER/REPO, GH_REPO, then `gh repo set-default`, then
# the clone (with several remotes and no default, any held remote holds). What
# $(...) and backticks run is checked as a command wherever it sits. Quoted text
# and heredoc bodies are data, unless the line feeds them to a shell or
# interpreter (a pipe, here-string, heredoc, process substitution, `sh -c`,
# `eval`): then they are checked as commands too, in every folder the line
# visits, three levels deep (deeper is blocked). In code, a command written as
# an argument list (subprocess.run([...]), spawn("git", [...])) or as a string
# passed to a call (os.system("gh ...")) is read as the shell line it stands
# for. Escaped quotes and $'...' are read the way bash reads them. A list that
# exists but cannot be read holds every repository. The rule is for an agent that means well: it
# catches the forms such an agent writes, not deliberate evasion.
#
# Not covered: a script that builds the merge URL on one line and sends it on
# another, and anything done in a browser. Like the third-party rule, this stops
# an agent that means well, not one that is trying to get around it.

MERGE_HOLD = _r("CRITICAL", "merge-hold", r"(?!)",
                "it merges into a repository on the merge-hold list")

MERGE_HOLD_REASON = (
    "[caduceus-guard] BLOCKED (merge-hold): this command merges a pull request, or "
    "pushes to the default branch, in a repository on Alex's merge-hold list (a GraphQL "
    "merge is blocked everywhere, because the guard cannot see its repository). Hermes "
    "does not merge there; who merges is decided outside Hermes. Do not look for another "
    "route. Leave the pull request open and ready, say in your task or reply that it is "
    "ready to merge, with the head commit, and stop.")

_DEFAULT_BRANCHES = ("main", "master")
_REPO_OPT = re.compile(r"(?:\s-R\s*|--repo[=\s]+)['\"]?" + _HOST + r"(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)")
_GH_REPO_ENV = re.compile(r"\bGH_REPO=['\"]?" + _HOST + r"(?P<owner>[\w.-]+)/(?P<repo>[\w.-]+)")
# Commands that run the command after them: `timeout 60 gh ...`, `nice -n 10 git ...`.
_WRAP = (r"(?:(?:xargs|env|command|exec|nohup|time|sudo|doas|nice|caffeinate|stdbuf|unbuffer|ionice|chronic)"
         r"\s+(?:-\S+\s+(?:[^-\s]\S*\s+)?)*|timeout\s+(?:-\S+\s+(?:[^-\s]\S*\s+)?)*\d\S*\s+)")
_CMD_START = (r"(?:^" + _KEYWORDS + r"|\$\(|`|\b(?:ba|z)?sh\s+-l?c\s+['\"]|\beval\s+['\"]?"
              r"|\b" + _WRAP + r")")
_ENV_ASSIGN = r"(?:[A-Za-z_]\w*=(?:'[^']*'|\"[^\"]*\"|\S+)\s+)*"
_GH_PR_MERGE = re.compile(
    _CMD_START + r"\s*" + _ENV_ASSIGN
    + r"(?:\S*/)?gh\s+pr\s+(?:(?:-R|--repo)(?:=|\s+)\S+\s+)*merge\b")   # `gh pr --repo X merge` too
_GH_PR_CHECKOUT = re.compile(
    _CMD_START + r"\s*" + _ENV_ASSIGN + r"(?:\S*/)?gh\s+pr\s+(?:(?:-R|--repo)(?:=|\s+)\S+\s+)*checkout\b")
_GIT_SWITCH = re.compile(r"^" + _KEYWORDS + _ENV_ASSIGN + r"(?:\S*/)?git(?P<pre>" + _GIT_GLOBAL_OPTS
                         + r")\s+(?P<verb>switch|checkout)\b(?P<post>.*)", re.S)
_HELP = re.compile(r"(?:^|\s)(?:--help|-h)(?=\s|$)")
# A shell or interpreter that may run what a pipe, heredoc or here-string feeds it.
_INTERPRETER = re.compile(
    r"^" + _KEYWORDS + r"(?:" + _WRAP + r")*" + _ENV_ASSIGN
    + r"(?:\S*/)?(?:(?:ba|z|da|k|c|tc|fi)?sh|python[\d.]*|node|deno|bun|perl|ruby|php|osascript|pwsh"
      r"|lua|tclsh|g?awk|xargs|parallel|eval|source|\.)(?=\s|$)")
# `sh -c '...'`, `eval "..."`: the quoted text is the command.
_SHELL_C = re.compile(r"(?:^|[\s(`])(?:\S*/)?(?:(?:ba|z|da|k)?sh\s+(?:-[a-zA-Z]+\s+)*-[a-zA-Z]*c[a-zA-Z]*|eval)\s+[\'\"$]")
# A command written as an argument list: subprocess.run(["git", "push", ...]), spawn("gh", ["pr", ...]).
_ARGV_SEQ = re.compile(
    r"""(?:(?P<q>['"])(?P<prog>(?:[^'"\s]*/)?(?:gh|git))(?P=q)\s*,\s*)?[\[(](?P<body>[^\[\]()]*)[\])]""")
_STR_LIT = re.compile(r"""^[rRbBuUfF]{0,2}(['"`])(.*)\1$""", re.S)
_HEREDOC = re.compile(r"<<(?P<strip>-?)[ \t]*(?:'(?P<sq>[^'\n]*)'|\"(?P<dq>[^\"\n]*)\"|(?P<esc>\\?)(?P<bare>[^\s;&|<>()'\"]+))")
# A string in code that holds a command: os.system('gh ...'), run("git ...", shell=True).
_CODE_CMD = re.compile(r"^\s*(?:\S*/)?(?:gh|git)\s")
_REDIR = re.compile(r"^(?:\d*|&)(?:>>?|<<?<?|>&|<&|>\|)(?P<target>.*)$")
_GH_PR_MERGE_ARGV = re.compile(r"""['"](?:\S*/)?gh['"]\s*,\s*['"]pr['"]\s*,\s*['"]merge['"]""")
_REST_MERGE = re.compile(
    r"repos/(?P<owner>[\w.{}:-]+)/(?P<repo>[\w.{}:-]+)/(?:pulls/[^/\s'\"]+/merge|merges)(?![\w/-])")
_GQL_MERGE = re.compile(
    r"\b(?:mergePullRequest|enablePullRequestAutoMerge|enqueuePullRequest|mergeBranch)\b")
_GH_API_GRAPHQL = re.compile(_CMD_START + r"\s*" + _ENV_ASSIGN + r"(?:\S*/)?gh\s+api\b.*\bgraphql\b")
_PUSH_ALL = {"--all", "--mirror", "--branches"}
_DRY_RUN = re.compile(r"--dry-run|-[a-zA-Z]*n[a-zA-Z]*")
# Commands that only carry text: what is quoted in them is prose, not something run.
_PROSE_CMD = re.compile(
    r"^" + _KEYWORDS + _ENV_ASSIGN + r"(?:\S*/)?(?:gh\s+(?:pr|issue)\s+(?:comment|create|edit|review|close|reopen)"
    r"|gh\s+release\s+(?:create|edit)|hermes\s+(?:kanban|send)\b|git\s+(?:commit|tag)|echo|printf)\b")
_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")


def _unquote_prose(seg: str) -> str:
    """Blank the quoted text of a text-only command. What a $(...) or backtick
    in it runs has already been taken out and is checked on its own."""
    return _QUOTED.sub("''", seg) if _PROSE_CMD.match(seg) else seg


def _heredoc_spec(m) -> Tuple[bool, str, bool]:
    """(strip leading tabs, delimiter, body is expanded) of a `<<WORD` match."""
    delim = next(g for g in (m.group("sq"), m.group("dq"), m.group("bare")) if g is not None)
    return bool(m.group("strip")), delim, m.group("bare") is not None and not m.group("esc")


def _heredoc_bodies(cmd: str, i: int, pending: list) -> Tuple[int, List[Tuple[str, bool]]]:
    """Read, from `i`, the bodies of the heredocs opened on the line before."""
    bodies = []
    for strip, delim, expands in pending:
        lines = []
        while i < len(cmd):
            j = cmd.find("\n", i)
            j = len(cmd) if j < 0 else j
            line, i = cmd[i:j], j + 1
            if (line.lstrip("\t") if strip else line) == delim:
                break
            lines.append(line)
        bodies.append(("\n".join(lines), expands))
    return min(i, len(cmd)), bodies


def _comment_at(cmd: str, i: int) -> bool:
    return cmd[i] == "#" and (i == 0 or cmd[i - 1] in " \t\n;&|()")


def _subst_end(cmd: str, i: int) -> int:
    """Index just past the `)` that closes a `$(` whose body starts at `i`."""
    depth, quote, pending, n = 1, None, [], len(cmd)
    while i < n:
        ch = cmd[i]
        if quote == "'":
            quote = None if ch == "'" else quote
        elif quote == '"':
            if ch == "\\":
                i += 1
            elif ch == '"':
                quote = None
            elif cmd.startswith("$(", i):
                i = _subst_end(cmd, i + 2)
                continue
        elif ch == "\\":
            i += 1
        elif ch in "'\"":
            quote = ch
        elif _comment_at(cmd, i):
            end = cmd.find("\n", i)
            i = n if end < 0 else end
            continue
        elif ch == "\n" and pending:
            i, _ = _heredoc_bodies(cmd, i + 1, pending)
            pending = []
            continue
        elif cmd.startswith("<<", i) and not cmd.startswith("<<<", i) and _HEREDOC.match(cmd, i):
            m = _HEREDOC.match(cmd, i)
            pending.append(_heredoc_spec(m))
            i = m.end()
            continue
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return n


def _tick_end(cmd: str, i: int) -> int:
    """Index just past the backtick that closes one whose body starts at `i`."""
    while i < len(cmd):
        if cmd[i] == "\\":
            i += 2
            continue
        if cmd[i] == "`":
            return i + 1
        i += 1
    return len(cmd)


def _substitutions(text: str) -> List[str]:
    """The $(...) and backtick commands in text the shell expands (an unquoted heredoc)."""
    out, i = [], 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
            continue
        if text.startswith("$(", i):
            j = _subst_end(text, i + 2)
            out.append(text[i + 2:j - 1] if text[j - 1:j] == ")" else text[i + 2:j])
            i = j
            continue
        if text[i] == "`":
            j = _tick_end(text, i + 1)
            out.append(text[i + 1:j - 1] if text[j - 1:j] == "`" else text[i + 1:j])
            i = j
            continue
        i += 1
    return out


def _in_code_call(cmd: str, i: int) -> bool:
    """A quote at `i` opens a call's argument or an assignment, not a shell flag's value."""
    j = i - 1
    while j >= 0 and cmd[j].isspace():
        j -= 1
    if j < 0 or cmd[j] not in "([,=":
        return False
    if cmd[j] != "=":
        return True
    k = j - 1
    while k >= 0 and not cmd[k].isspace():
        k -= 1
    return not cmd[k + 1:j].startswith("-")     # `--body='...'` is a flag's value


def _shell_scan(cmd: str) -> Tuple[str, bool, List[str], List[str], List[str]]:
    """Read `cmd` the way the shell reads quotes. Returns:
    - the command with escaped quotes and backslashes turned into `_`, comments
      and heredoc bodies dropped and each $(...) or backtick body turned into
      `_` (so the segment splitter, which knows no escapes, sees what the shell does);
    - whether a pipe, here-string, heredoc or process substitution may feed text to a command;
    - the text of every quoted string and heredoc body (run only when fed to a shell);
    - every $(...) and backtick body (the shell runs these wherever they are);
    - quoted strings in code that hold a gh or git command."""
    out: List[str] = []
    payloads: List[str] = []
    subs: List[str] = []
    calls: List[str] = []
    buf: List[str] = []
    pending: list = []
    quote, piped, code, i, n = None, False, False, 0, len(cmd)

    def closed():
        text = "".join(buf)
        buf.clear()
        payloads.append(text)
        if code and _CODE_CMD.match(text):
            calls.append(text)

    def substitution(at: int, tick: bool) -> int:
        j = _tick_end(cmd, at + 1) if tick else _subst_end(cmd, at + 2)
        body = cmd[at + 1:j - 1] if tick else cmd[at + 2:j - 1]
        subs.append(body)
        out.append("`_`" if tick else "$(_)")
        if quote:
            buf.append(cmd[at:j])
        return j

    while i < n:
        ch = cmd[i]
        if quote == "'":
            if ch == "'":
                closed()
                quote = None
            else:
                buf.append(ch)
            out.append(ch)
        elif quote == "$'":
            if ch == "\\" and i + 1 < n:
                nxt = cmd[i + 1]
                out.append("_" if nxt in "'\\" else cmd[i:i + 2])
                buf.append(nxt)
                i += 2
                continue
            if ch == "'":
                closed()
                quote = None
            else:
                buf.append(ch)
            out.append(ch)
        elif quote == '"':
            if ch == "\\" and i + 1 < n and cmd[i + 1] == "\n":
                i += 2                       # removed inside double quotes too
                continue
            if ch == "\\" and i + 1 < n:
                nxt = cmd[i + 1]
                out.append("_" if nxt in "\"\\" else cmd[i:i + 2])
                buf.append(nxt)
                i += 2
                continue
            if cmd.startswith("$(", i) or ch == "`":
                i = substitution(i, ch == "`")
                continue
            if ch == '"':
                closed()
                quote = None
            else:
                buf.append(ch)
            out.append(ch)
        else:
            if ch == "\\" and i + 1 < n and cmd[i + 1] == "\n":
                out.append(" ")              # line continuation: one command
                i += 2
                continue
            if ch == "\\" and i + 1 < n:
                out.append("_" if cmd[i + 1] in "'\"" else cmd[i:i + 2])
                i += 2
                continue
            if _comment_at(cmd, i):
                end = cmd.find("\n", i)     # a comment runs to the end of the line
                i = n if end < 0 else end
                continue
            if ch == "\n" and pending:
                out.append("\n")
                i, bodies = _heredoc_bodies(cmd, i + 1, pending)
                pending = []
                for body, expands in bodies:
                    payloads.append(body)
                    if expands:
                        subs.extend(_substitutions(body))
                continue
            if cmd.startswith("$(", i) or ch == "`":
                i = substitution(i, ch == "`")
                continue
            if cmd.startswith("$'", i):
                quote, code = "$'", False
                out.append("$'")
                i += 2
                continue
            heredoc = _HEREDOC.match(cmd, i) if cmd.startswith("<<", i) and not cmd.startswith("<<<", i) else None
            if heredoc:
                pending.append(_heredoc_spec(heredoc))
                piped = True                 # a heredoc feeds its body to the command
                out.append(cmd[i:heredoc.end()])
                i = heredoc.end()
                continue
            if cmd.startswith("<<<", i):
                piped = True                 # here-string: its word is fed to the command
                out.append("<<<")
                i += 3
                continue
            if ch in "'\"":
                quote, code = ch, _in_code_call(cmd, i)
            elif ch == "|" and not cmd.startswith("||", i) and (i == 0 or cmd[i - 1] != "|"):
                piped = True
            elif cmd.startswith(("<(", ">("), i):
                piped = True     # process substitution: text may be run
            out.append(ch)
        i += 1
    return "".join(out), piped, payloads, subs, calls


class _HoldAll(frozenset):
    """Stands for the list when it exists but cannot be read: every repository is held."""
    def __contains__(self, item):
        return True

    def __bool__(self):
        return True


def merge_hold_repos() -> frozenset:
    """owner/repo slugs, lowercased, from $CADUCEUS_HOME/merge-hold.txt. No file,
    no hold; a file that cannot be read holds every repository."""
    try:
        text = config.merge_hold_path().read_text()
    except FileNotFoundError:
        return frozenset()
    except (OSError, UnicodeDecodeError) as exc:
        _log({"action": "error", "rule": "merge-hold", "error": f"hold list unreadable: {exc!r}"[:200]})
        return _HoldAll()
    out = set()
    for line in text.splitlines():
        slug = line.split("#", 1)[0].strip().lower()
        if re.fullmatch(r"[\w.-]+/[\w.-]+", slug):
            out.add(slug.removesuffix(".git"))
    return frozenset(out)


def _slug(owner: str, repo: str) -> str:
    return f"{owner}/{repo}".lower().removesuffix(".git")


def _placeholder(owner: str, repo: str) -> bool:
    return bool(re.search(r"[{:]", owner + repo))


def _mentions_held(seg: str, holds) -> bool:
    return any(re.search(r"(?<![\w.-])" + re.escape(h) + r"(?![\w-])", seg, re.I) for h in holds)


# `git -c k=v push ...`: the push reads that config, so the guard's own git reads do too.
_GIT_CFG: "contextvars.ContextVar[Tuple[str, ...]]" = contextvars.ContextVar("merge_hold_git_cfg", default=())


def _git_out(directory: Optional[str], *args: str) -> List[str]:
    """Lines of `git -C directory <args>`; empty on any failure."""
    if not directory or not os.path.isdir(directory):
        return []
    cfg = [x for kv in _GIT_CFG.get() for x in ("-c", kv)]
    try:
        res = subprocess.run(["git", "-C", directory, *cfg, *args], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return []
    return [l.strip() for l in res.stdout.splitlines() if l.strip()] if res.returncode == 0 else []


def _remote_slugs(directory: Optional[str], push_only: bool = False,
                  fetch_only: bool = False) -> Dict[str, set]:
    """GitHub repositories of each remote: fetch and push URLs, or one kind only."""
    found: Dict[str, set] = {}
    for line in _git_out(directory, "remote", "-v"):
        parts = line.split()
        if len(parts) < 2 or (push_only and parts[-1] != "(push)") \
                or (fetch_only and parts[-1] != "(fetch)"):
            continue
        m = _GITHUB_URL.search(parts[1])
        if m:
            found.setdefault(parts[0], set()).add(_slug(m.group("owner"), m.group("repo")))
    return found


def _clone_is_held(directory: Optional[str], holds) -> bool:
    """The repository gh works on in this clone: the one `gh repo set-default`
    chose, else any remote's (with several, gh asks which; a seat cannot answer)."""
    chosen = set()
    for line in _git_out(directory, "config", "--get-regexp", r"^remote\..*\.gh-resolved$"):
        key, _, value = line.partition(" ")
        remote, value = key[len("remote."):-len(".gh-resolved")], value.strip()
        if value == "base":
            chosen |= _remote_slugs(directory, fetch_only=True).get(remote, set())
        else:
            m = re.fullmatch(r"(?:[\w-]+(?:\.[\w-]+)+/)?([\w.-]+)/([\w.-]+)", value)
            if m:
                chosen.add(_slug(m.group(1), m.group(2)))
    if chosen:
        return any(s in holds for s in chosen)
    return any(s in holds for slugs in _remote_slugs(directory).values() for s in slugs)


def _target_is_held(seg: str, cur: Optional[str], holds, api=None) -> bool:
    """A literal REST endpoint wins (gh fills GH_REPO only into {owner}/{repo});
    then a repository named by --repo, GH_REPO or a URL; then a held repository
    written anywhere in the command (a script's argv); then the clone it runs in.
    When the list cannot be read, every merge is held."""
    if isinstance(holds, _HoldAll):
        return True
    if api is not None and not _placeholder(api.group("owner"), api.group("repo")):
        return _slug(api.group("owner"), api.group("repo")) in holds
    bare = _QUOTED.sub(lambda q: "''" if re.search(r"\s", q.group(0)) else q.group(0), seg)  # no message text
    flags = list(_REPO_OPT.finditer(bare))
    if flags:                                # --repo wins over GH_REPO; the last one counts
        return _slug(flags[-1].group("owner"), flags[-1].group("repo")) in holds
    env = _GH_REPO_ENV.search(bare) or _GH_REPO_ENV.search("GH_REPO=" + os.environ.get("GH_REPO", ""))
    if env:
        return _slug(env.group("owner"), env.group("repo")) in holds
    url = _GITHUB_URL.search(bare)
    if url:
        return _slug(url.group("owner"), url.group("repo")) in holds
    return _mentions_held(seg, holds) or _clone_is_held(cur, holds)


def _is_write_call(seg: str) -> bool:
    if _READ_METHOD.search(seg):
        return False
    if _WRITE_METHOD.search(seg):
        return True
    if _GH_API.search(seg):
        return bool(_GH_FIELD.search(seg))
    if re.search(r"\bcurl\b", seg):
        return bool(_CURL_BODY.search(seg))
    if re.search(r"\b(?:put|post)\b", seg, re.I):     # requests.put(...), method: "POST"
        return True
    if not re.search(r"\bfetch\(", seg):
        return False
    if re.search(r"\bbody\s*:", seg):
        return True
    method = re.search(r"\bmethod\s*:\s*(?P<v>\S+)", seg)
    return bool(method) and not re.match(r"""['"`](?:GET|HEAD)['"`]""", method.group("v"), re.I)


def _current_branch(directory: Optional[str]) -> Optional[str]:
    out = _git_out(directory, "symbolic-ref", "--short", "-q", "HEAD")
    return out[0] if out else None


_ASK = object()          # previous branch not read yet
_PR_HEAD = "\0pr-head"   # after `gh pr checkout`: the pull request's branch, never its base


def _branch_state(directory: Optional[str], branches: Dict) -> list:
    """[current, previous] branch of `directory` as the line has left it so far."""
    if directory not in branches:
        branches[directory] = [_current_branch(directory), _ASK]
    return branches[directory]


def _switch_target(verb: str, tokens: List[str]) -> Tuple[bool, Optional[str]]:
    """What `git switch|checkout <tokens>` leaves checked out: (switched, branch).
    The branch is None when detached and "-" for the previous one."""
    positional, i = [], 0
    while i < len(tokens):
        t = tokens[i]
        if t == "--":
            return False, None               # paths: no switch
        if t in ("-c", "-C", "--create", "--force-create", "-b", "-B", "--orphan") and i + 1 < len(tokens):
            return True, tokens[i + 1]
        if re.fullmatch(r"-[cCbB].+", t):
            return True, t[2:]
        if t.startswith(("--create=", "--force-create=", "--orphan=")):
            return True, t.partition("=")[2]
        if t in ("-d", "--detach"):
            return True, None
        if t == "-" or not t.startswith("-"):
            positional.append(t)
        i += 1
    if not positional or (verb == "checkout" and len(positional) > 1):
        return False, None                   # checkout <tree-ish> <paths>
    return True, positional[0]


def _tokens(text: str) -> List[str]:
    try:
        return shlex.split(text)
    except ValueError:
        return text.split()


def _note_switch(seg: str, cur: Optional[str], branches: Dict) -> bool:
    """Record a branch switch in `seg`, so a later push in the same line reads
    the branch it will run on. True when `seg` switches."""
    m = _GIT_SWITCH.match(seg)
    if m:
        c = _GIT_C.search(m.group("pre"))
        directory = _path(cur, c.group("path")) if c else cur
        switched, target = _switch_target(m.group("verb"), _tokens(m.group("post")))
        if not switched:
            return False
    elif _GH_PR_CHECKOUT.search(seg):
        directory, target = cur, _PR_HEAD
    else:
        return False
    state = _branch_state(directory, branches)
    if target == "-":
        prev = state[1]
        if prev is _ASK:
            out = _git_out(directory, "rev-parse", "--abbrev-ref", "@{-1}")
            prev = out[0] if out else None
        target = prev
    branches[directory] = [target, state[0]]
    return True


def _hits_default_branch(dst: str, branch: Optional[str]) -> bool:
    """`dst` is a push destination: a branch, refs/heads/<x>, HEAD (which is
    `branch`), a pattern, or empty for a matching push (`:`)."""
    if dst in ("", ":"):
        return True                          # matching push: every branch both sides have
    if dst == "HEAD":
        dst = branch or ""
    if "*" in dst:
        return any(fnmatch.fnmatchcase(name, dst) for b in _DEFAULT_BRANCHES
                   for name in (b, "heads/" + b, "refs/heads/" + b))
    return dst.removeprefix("refs/").removeprefix("heads/") in _DEFAULT_BRANCHES


def _config(directory: Optional[str], key: str) -> Optional[str]:
    out = _git_out(directory, "config", "--get", key)
    return out[0] if out else None


def _config_true(directory: Optional[str], key: str) -> bool:
    return _git_out(directory, "config", "--type=bool", "--get", key) == ["true"]


def _full_ref(ref: str) -> str:
    return ref if ref.startswith("refs/") else "refs/heads/" + ref


def _push_remote(directory: Optional[str], branch: Optional[str]) -> str:
    """The remote a push with none named goes to, the way git picks it."""
    keys = ([f"branch.{branch}.pushRemote"] if branch else []) + ["remote.pushDefault"] \
        + ([f"branch.{branch}.remote"] if branch else [])
    for key in keys:
        value = _config(directory, key)
        if value:
            return value
    return "origin"


def _implicit_destinations(directory: Optional[str], remote: Optional[str],
                           branch: Optional[str]) -> List[str]:
    """Where a push with no refspec lands: the remote's configured push
    refspecs, else what push.default makes of the current branch."""
    if remote:
        configured = _git_out(directory, "config", "--get-all", f"remote.{remote}.push")
        if configured:
            return [spec.lstrip("+").partition(":")[2] if ":" in spec else spec.lstrip("+")
                    for spec in configured]
    if branch is None:
        return []
    mode = (_config(directory, "push.default") or "simple").lower()
    if mode == "nothing":
        return []
    if mode == "matching":
        return [":"]
    if mode in ("upstream", "tracking"):
        merge = _config(directory, f"branch.{branch}.merge")
        return [merge] if merge else []
    return [branch]                          # current, simple


def _push_hits_held(seg: str, cur: Optional[str], holds, branches: Optional[Dict] = None) -> bool:
    m = _GIT_PUSH.search(seg)
    if not m:
        return False
    cfg = tuple(v.strip("'\"") for v in re.findall(r"\s-c\s+('[^']*'|\"[^\"]*\"|\S+)", m.group("pre")))
    token = _GIT_CFG.set(cfg)
    try:
        return _push_decision(m, cur, holds, {} if branches is None else branches)
    finally:
        _GIT_CFG.reset(token)


def _push_decision(m, cur: Optional[str], holds, branches: Dict) -> bool:
    c = _GIT_C.search(m.group("pre"))
    directory = _path(cur, c.group("path")) if c else cur
    positional, flags, repo_opt, pending, skip = [], set(), None, None, False
    for tok in _tokens(m.group("post")):
        if skip:                             # the file of a `>` written apart
            skip = False
            continue
        redir = _REDIR.match(tok)
        if redir or tok == "&":              # redirection or background: not an argument
            skip = bool(redir) and not redir.group("target")
            continue
        if pending:
            if pending == "--repo":
                repo_opt = tok
            pending = None
        elif tok in _PUSH_VALUE_FLAGS:
            pending = tok
        elif tok.startswith("-"):
            name, eq, value = tok.partition("=")
            flags.add(name)
            if name == "--repo" and eq:
                repo_opt = value
        else:
            positional.append(tok)
    if any(_DRY_RUN.fullmatch(f) for f in flags) or flags & {"--help", "-h"}:
        return False                         # updates no ref
    branch = _branch_state(directory, branches)[0]
    target = positional[0] if positional else (repo_opt or _push_remote(directory, branch))
    url = _GITHUB_URL.search(target)
    remote = None if url else target
    if isinstance(holds, _HoldAll):
        held = True
    elif url:
        held = _slug(url.group("owner"), url.group("repo")) in holds
    else:
        held = any(s in holds for s in _remote_slugs(directory, push_only=True).get(remote, ()))
    if not held:
        return False
    if flags & _PUSH_ALL:
        return True
    if remote and _config_true(directory, f"remote.{remote}.mirror"):
        return True                          # a mirror remote gets every ref
    refspecs = positional[1:]
    if not refspecs:
        if "--tags" in flags:
            return False                     # tags only
        return any(_hits_default_branch(d, branch)
                   for d in _implicit_destinations(directory, remote, branch))
    mapped = [c.lstrip("+").partition(":") for c in
              (_git_out(directory, "config", "--get-all", f"remote.{remote}.push") if remote else [])]
    for spec in refspecs:
        spec = spec.lstrip("+")
        if spec == ":":
            return True
        src, colon, dst = spec.partition(":")
        if _hits_default_branch(dst if colon else src, branch):
            return True
        if not colon:                        # remote.<r>.push may send this source elsewhere
            name = _full_ref(branch if src == "HEAD" and branch else src)
            if any(c_colon and fnmatch.fnmatchcase(name, _full_ref(c_src))
                   and _hits_default_branch(c_dst, branch) for c_src, c_colon, c_dst in mapped):
                return True
    return False


_MAX_DEPTH = 3     # quoted commands inside quoted commands; deeper than this is blocked


def _split_commas(body: str) -> List[str]:
    parts, buf, quote = [], [], None
    for ch in body:
        if quote:
            quote = None if ch == quote else quote
        elif ch in "'\"`":
            quote = ch
        elif ch == ",":
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def _argv_commands(seg: str) -> List[str]:
    """Commands written as argument lists, as the shell line each stands for.
    An element that is not a string literal becomes `_`."""
    out = []
    for m in _ARGV_SEQ.finditer(seg):
        words = [m.group("prog")] if m.group("prog") else []
        for el in _split_commas(m.group("body")):
            el = el.strip()
            if el:
                lit = _STR_LIT.match(el)
                words.append(lit.group(2) if lit else "_")
        if words and re.fullmatch(r"(?:\S*/)?(?:gh|git)", words[0]):
            out.append(" ".join(shlex.quote(w) for w in words))
    return out


def _segment_hits(seg: str, cur: Optional[str], holds, branches: Dict) -> bool:
    """One command: a merge of a held repository's pull request, or a push to its default branch."""
    if _GH_PR_MERGE.search(seg):
        bare = _QUOTED.sub("''", seg)
        if not re.search(r"--disable-auto\b", bare) and not _HELP.search(bare) \
                and _target_is_held(seg, cur, holds):
            return True
    rest = _REST_MERGE.search(seg)
    if rest and _is_write_call(seg) and _target_is_held(seg, cur, holds, api=rest):
        return True
    return _push_hits_held(seg, cur, holds, branches)


def merge_hold_violation(cmd: str, cwd: Optional[str] = None, _depth: int = 0) -> bool:
    """True when `cmd` merges a pull request, or pushes to the default branch,
    in a repository on the merge-hold list. Follows `cd` through the command."""
    try:
        holds = merge_hold_repos()
        if not holds:
            return False
        if _depth > _MAX_DEPTH:
            return True                      # no real command nests this deep
        norm, piped, payloads, subs, calls = _shell_scan(cmd)
        start = cwd if cwd and os.path.isabs(cwd) else None
        raw = _walk(norm, start)[0]
        # Quoted text is prose only in a text-only command: when the line feeds a
        # shell or interpreter, a quoted string may be what that runs.
        feeds = piped and any(_INTERPRETER.match(seg) for seg, _ in raw)
        steps = raw if feeds else [(_unquote_prose(seg), cur) for seg, cur in raw]
        text = "\n".join(seg for seg, _ in steps)
        # The mutation may sit anywhere (a file written first, stdin); the call must not be prose.
        if _GQL_MERGE.search(cmd) and ("api.github.com/graphql" in text
                                        or any(_GH_API_GRAPHQL.search(seg) for seg, _ in steps)):
            return True
        dirs = list(dict.fromkeys([start] + [cur for _, cur in raw]))
        # Text that may be run is checked in every folder the line visits: what
        # $(...) and backticks run, command strings in code, and quoted strings
        # and heredoc bodies fed to a shell (or to `sh -c`, `eval`).
        run = subs + calls + (payloads if feeds else
                              [p for (step, _), (seg, _) in zip(steps, raw)
                               if _SHELL_C.search(step) for p in _shell_scan(seg)[2]])
        if any(merge_hold_violation(p, d, _depth + 1) for p in run if p.strip() for d in dirs):
            return True
        branches: Dict = {}                  # branches the line switches to, by folder
        for seg, cur in steps:
            if _note_switch(seg, cur, branches):
                continue
            argv = _argv_commands(seg)
            if any(_segment_hits(a, cur, holds, branches) for a in argv):
                return True
            if _segment_hits(seg, cur, holds, branches):
                return True
            if _GH_PR_MERGE_ARGV.search(seg) and not any(_GH_PR_MERGE.search(a) for a in argv) \
                    and _target_is_held(seg, cur, holds):
                return True                  # an argument list the guard could not read
        return False
    except Exception as exc:    # a parsing bug must not take every seat's shell down
        _log({"action": "error", "rule": "merge-hold", "error": repr(exc)[:200]})
        return False


# Where a session's terminal is. Hermes keeps the terminal's directory between
# calls (`cd repo` in one call, a bare `git push` in the next) and holds it in
# memory, where a hook cannot read it; the payload's `cwd` is the Hermes process
# directory. So the guard keeps its own record per session, from the `cd`s it
# sees. A per-command `workdir` never moves the session (same as Hermes).

def _session_dir_file(session: str):
    d = config.caduceus_home() / "session-cwd"
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    return d / (hashlib.sha256(session.encode()).hexdigest()[:24] + ".txt")


def _recall_dir(session: str) -> Optional[str]:
    if not session:
        return None
    try:
        return _session_dir_file(session).read_text().strip() or None
    except OSError:
        return None


def _remember_dir(session: str, directory: Optional[str]) -> None:
    if not session:
        return
    try:
        f = _session_dir_file(session)
        if directory:
            f.write_text(directory)
        else:
            f.unlink(missing_ok=True)
        stale = time.time() - 7 * 86400
        for old in f.parent.iterdir():
            if old.stat().st_mtime < stale:
                old.unlink(missing_ok=True)
    except OSError:
        pass


def _start_dir(tool_input, session: str, cwd: Optional[str]) -> Tuple[Optional[str], bool]:
    """(directory the command starts in, whether it came from `workdir`)."""
    workdir = tool_input.get("workdir") if isinstance(tool_input, dict) else None
    if isinstance(workdir, str) and os.path.isabs(os.path.expanduser(workdir)):
        return os.path.expanduser(workdir), True
    return _recall_dir(session) or cwd, False


def _track_session_dir(tool_input, session: str, start: Optional[str]) -> None:
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    if not isinstance(command, str):
        return
    try:
        _, final, moved = _walk(command, start if start and os.path.isabs(start) else None)
    except Exception:
        return
    if moved:
        _remember_dir(session, final)


# ---------------------------------------------------------------- approvals

def token_path(cmd: str):
    return config.approvals_dir() / f"{command_hash(cmd)}.json"


def grant(cmd: str, grantor: str, ttl: int = TOKEN_TTL_SECONDS) -> Dict:
    tok = {
        "hash": command_hash(cmd),
        "command": normalize_command(cmd)[:500],
        "grantor": grantor,
        "granted_at": time.time(),
        "expires_at": time.time() + ttl,
    }
    p = token_path(cmd)
    p.write_text(json.dumps(tok, indent=2))
    os.chmod(p, 0o600)
    return tok


def check_token(cmd: str) -> Optional[Dict]:
    p = token_path(cmd)
    if not p.exists():
        return None
    try:
        tok = json.loads(p.read_text())
    except Exception:
        return None
    if tok.get("expires_at", 0) < time.time():
        try:
            p.unlink()
        except OSError:
            pass
        return None
    return tok


def consume_token(cmd: str) -> None:
    """One approval, one execution."""
    try:
        token_path(cmd).unlink()
    except OSError:
        pass


def list_tokens() -> List[Dict]:
    out = []
    for p in config.approvals_dir().glob("*.json"):
        try:
            tok = json.loads(p.read_text())
            tok["valid"] = tok.get("expires_at", 0) >= time.time()
            out.append(tok)
        except Exception:
            continue
    return out


# ---------------------------------------------------------------- hook entry

def _extract_commands(tool_input) -> List[str]:
    """Hermes terminal tool sends {'command': ...}; be defensive and scan
    every string value so renamed keys can't sneak past the guard."""
    cmds: List[str] = []
    if isinstance(tool_input, dict):
        for v in tool_input.values():
            if isinstance(v, str) and v.strip():
                cmds.append(v)
            elif isinstance(v, (dict, list)):
                cmds.extend(_extract_commands(v))
    elif isinstance(tool_input, list):
        for v in tool_input:
            cmds.extend(_extract_commands(v))
    elif isinstance(tool_input, str):
        cmds.append(tool_input)
    return cmds


def _log(event: Dict) -> None:
    event["ts"] = time.time()
    try:
        with open(config.guard_log_path(), "a") as f:
            f.write(json.dumps(event) + "\n")
    except OSError:
        pass


THIRD_PARTY_REASON = (
    "[caduceus-guard] BLOCKED (third-party-repo): this command writes to a GitHub "
    "repository Alex does not own. Alex's rule, 2026-10-08: Hermes does not push to, "
    "comment on, edit or open pull requests or issues in other people's repositories, "
    "and does not push to his forks that back them. No approval exists for this and "
    "no other route is acceptable. Stop and tell Alex what you were going to do.")


def decide(payload: Dict, only: Optional[str] = None) -> Tuple[int, Optional[Dict]]:
    """Decide, then note where the session's terminal ends up (see _recall_dir)."""
    tool_input = payload.get("tool_input") or {}
    session = payload.get("session_id", "") or ""
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    start, from_workdir = _start_dir(tool_input, session, cwd)
    code, out = _decide(payload, only, start)
    if code == 0 and not from_workdir:
        _track_session_dir(tool_input, session, start)
    return code, out


def _decide(payload: Dict, only: Optional[str], cwd: Optional[str]) -> Tuple[int, Optional[Dict]]:
    """Core decision: returns (exit_code, stdout_json|None).

    exit 2 + {"decision":"block"} => Hermes blocks the tool call.
    exit 0 + None                 => allowed.

    only="third-party" applies the repository rules (third-party and merge
    hold) and nothing else: no destructive-command rules, no budget. That is
    the hook for the operator's own profile, which he drives unguarded by
    choice (see seatsetup).
    """
    tool_input = payload.get("tool_input") or {}
    session = payload.get("session_id", "")
    if only == "third-party":
        for cmd in _extract_commands(tool_input):
            for rule, reason, hit in ((THIRD_PARTY, THIRD_PARTY_REASON, third_party_violation),
                                      (MERGE_HOLD, MERGE_HOLD_REASON, merge_hold_violation)):
                if hit(cmd, cwd):
                    _log({"action": "block", "rule": rule.name, "severity": "CRITICAL",
                          "cmd": normalize_command(cmd)[:300], "session": session})
                    return 2, {"decision": "block", "reason": reason}
        return 0, None
    verdicts = []
    for cmd in _extract_commands(tool_input):
        rule = evaluate(cmd, cwd)
        if rule is None:
            continue
        verdicts.append((rule, cmd))

    # Check budget before pattern matching (spec: budget is the primary choke point)
    budget = budgets.find_budget_for_session(session) if session else None
    budget_warn_context = None
    if budget:
        status, spend, ceiling = budgets.check_budget(budget.run_id)
        if status == "block":
            _log({
                "action": "block-budget",
                "run_id": budget.run_id,
                "spend": spend,
                "ceiling": ceiling,
                "session": session,
            })
            return 2, {
                "decision": "block",
                "reason": f"[caduceus-budget] BLOCKED: run {budget.run_id} exceeded ceiling. "
                         f"Spend ${spend:.4f} >= ceiling ${ceiling:.2f}. "
                         f"Raise ceiling with: cad budget set --run {budget.run_id} --ceiling <usd>"
            }
        elif status == "warn":
            _log({
                "action": "warn-budget",
                "run_id": budget.run_id,
                "spend": spend,
                "ceiling": ceiling,
                "session": session,
            })
            # F4 fix: capture warning context to return to model
            budget_warn_context = (
                f"[caduceus-budget] WARNING: run {budget.run_id} approaching ceiling. "
                f"Spend ${spend:.4f} / ${ceiling:.2f} ({spend/ceiling*100:.0f}%). "
                f"Consider wrapping up soon."
            )

    if not verdicts:
        # F4 fix: return budget warning context if we have one
        if budget_warn_context:
            return 0, {"context": budget_warn_context}
        return 0, None

    # highest severity wins
    verdicts.sort(key=lambda rc: -SEVERITY_RANK[rc[0].severity])
    rule, cmd = verdicts[0]

    if rule.severity == "CRITICAL":
        _log({"action": "block", "rule": rule.name, "severity": "CRITICAL",
              "cmd": normalize_command(cmd)[:300], "session": session})
        if rule is THIRD_PARTY:
            return 2, {"decision": "block", "reason": THIRD_PARTY_REASON}
        if rule is MERGE_HOLD:
            return 2, {"decision": "block", "reason": MERGE_HOLD_REASON}
        return 2, {"decision": "block", "reason":
                   f"[caduceus-guard] BLOCKED ({rule.name}): {rule.why}. "
                   f"No override exists for CRITICAL commands. Find another way."}

    if rule.severity == "HIGH":
        tok = check_token(cmd)
        if tok:
            consume_token(cmd)
            _log({"action": "allow-approved", "rule": rule.name, "severity": "HIGH",
                  "cmd": normalize_command(cmd)[:300], "grantor": tok.get("grantor"),
                  "session": session})
            return 0, None
        h = command_hash(cmd)
        _log({"action": "block-pending-approval", "rule": rule.name,
              "severity": "HIGH", "hash": h,
              "cmd": normalize_command(cmd)[:300], "session": session})
        return 2, {"decision": "block", "reason":
                   f"[caduceus-guard] HELD ({rule.name}): {rule.why}. "
                   f"Two-person rule applies. A DIFFERENT seat or the operator must run: "
                   f"cad approve grant --grantor <seat|alex> -- {normalize_command(cmd)[:200]} "
                   f"(hash {h}, token valid {TOKEN_TTL_SECONDS//60}m, single use). "
                   f"Do not retry until approved."}

    _log({"action": "warn", "rule": rule.name, "severity": "WARN",
          "cmd": normalize_command(cmd)[:300], "session": session})
    return 0, {"context": f"[caduceus-guard] note ({rule.name}): {rule.why}"}


def hook_main(only: Optional[str] = None) -> int:
    """stdin: Hermes hook JSON. stdout: decision JSON. Exit 2 blocks."""
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0  # malformed input: fail open here; fail_closed in config covers crashes
    code, out = decide(payload, only=only)
    if out is not None:
        sys.stdout.write(json.dumps(out))
    return code
