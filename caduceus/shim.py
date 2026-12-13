"""gh and git shims that keep Hermes from merging in held repositories (see mergehold.py).

`cad shim install` writes two small sh scripts, `gh` and `git`, into $CADUCEUS_HOME/shims
and puts that folder first on PATH for Hermes: in every profile's terminal (a file
Hermes sources last, after the login profile) and in the gateway's launchd PATH (for
code_execution). A script finds the real binary, the next one on PATH, and runs it at
once unless the command might merge or push. Then it asks this module first:

    python -I -m caduceus.shim git|gh <real binary> <args...>

Exit 0 lets the command run; exit 1 stops it, with the reason on stderr. This module
never calls gh or git through PATH, so nothing loops.

How a command is judged, with the arguments exactly as the shell passed them:

- git push. If no held repository appears in the arguments or in the clone's remote
  config, it runs. Otherwise git works out what the push would do: the same push with
  --dry-run --porcelain. If any ref it would create, update or delete is main, master
  or the branch the held remote's HEAD names (git ls-remote --symref), the push is
  stopped. HEAD, upstreams, push.default, pushurl, insteadOf, --all and --mirror are
  therefore git's answers. A dry run that fails stops the push. git send-pack and http-push with a held repository
  in sight are stopped.
- gh pr merge. If a held repository is in sight (the arguments, GH_REPO, the clone's
  remotes), gh is asked which pull request it means: `gh pr view` with the same
  selector and --repo. A held one is stopped, and so is one gh cannot resolve. --help
  and --disable-auto run.
- gh api. A write to a REST endpoint that merges or moves the default branch of a held
  repository is stopped: PUT pulls/N/merge, POST merges, a write to
  git/refs/heads/ or PUT or DELETE contents/ on main, master or the default branch gh
  repo view names. Arguments are read the way gh reads them: {owner}, {repo}, {branch}
  and the older :owner form, @file fields, and an --input body over any fields. A
  GraphQL mutation that merges, enables auto-merge, queues, or writes a commit or ref
  is stopped when a node or repository it names is held, or when gh cannot say.
- git and gh aliases are expanded first.

Not covered: commands git itself runs (hooks, `!` aliases, submodule foreach, rebase
--exec) find git's own copy in its exec path first. The real binary called by its full
path, or a PATH reset, skips the shims; the guard hook stops the plain forms. A browser.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Set, Tuple
from urllib.parse import unquote

from . import config, mergehold

ALLOW = 0
BLOCK = 1
Verdict = Tuple[int, str]

GIT_BUILTINS = frozenset("""
add am annotate apply archive bisect blame branch bugreport bundle cat-file check-attr
check-ignore check-mailmap check-ref-format checkout checkout-index cherry cherry-pick
citool clean clone column commit commit-graph commit-tree config count-objects credential
credential-cache credential-store describe diagnose diff diff-files diff-index diff-tree
difftool fast-export fast-import fetch fetch-pack filter-branch fmt-merge-msg for-each-ref
for-each-repo format-patch fsck fsck-objects gc get-tar-commit-id grep gui hash-object help
hook http-backend http-fetch http-push imap-send index-pack init init-db instaweb
interpret-trailers log ls-files ls-remote ls-tree mailinfo mailsplit maintenance merge
merge-base merge-file merge-index merge-one-file merge-tree mergetool mktag mktree
multi-pack-index mv name-rev notes p4 pack-objects pack-redundant pack-refs patch-id prune
prune-packed pull push quiltimport range-diff read-tree rebase receive-pack reflog refs
remote repack replace replay request-pull rerere reset restore rev-list rev-parse revert rm
send-email send-pack shortlog show show-branch show-index show-ref sparse-checkout stage
stash status stripspace submodule svn switch symbolic-ref tag unpack-file unpack-objects
update-index update-ref update-server-info upload-archive upload-pack var verify-commit
verify-pack verify-tag version whatchanged worktree write-tree
""".split())
GIT_PUSHES = frozenset({"push", "send-pack", "http-push"})
# Builtins the git script runs without asking: everything that cannot push.
GIT_FAST = tuple(sorted(GIT_BUILTINS - GIT_PUSHES))
_GIT_VALUE_OPTS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                             "--super-prefix", "--config-env"})
_PUSH_VALUE_OPTS = frozenset({"-o", "--push-option"})
_PUSH_NOISE = frozenset({"-q", "--quiet", "-v", "--verbose", "--progress", "--no-progress",
                         "--porcelain"})

GH_BUILTINS = frozenset("""
accessibility agent-task alias api attestation auth browse cache co codespace completion
config copilot extension gist gpg-key help issue label org pr preview project release repo
ruleset run search secret ssh-key status variable version workflow
""".split())
# gh flags that take a value, as (short, long); the long name is the key.
_MERGE_FLAGS = (("-A", "--author-email"), ("-b", "--body"), ("-F", "--body-file"),
                (None, "--match-head-commit"), ("-t", "--subject"), ("-R", "--repo"))
_API_FLAGS = (("-X", "--method"), ("-H", "--header"), ("-f", "--raw-field"), ("-F", "--field"),
              (None, "--input"), ("-q", "--jq"), ("-t", "--template"), (None, "--cache"),
              (None, "--hostname"), ("-p", "--preview"))
_HELP = frozenset({"-h", "--help"})

_GQL_WRITE = re.compile(r"\bmutation\b[\s\S]*?\b(?:mergePullRequest|enablePullRequestAutoMerge"
                        r"|enqueuePullRequest|mergeBranch|createCommitOnBranch|updateRefs?"
                        r"|pushToBranch)\s*\(")
_GQL_NAME = re.compile(r"repositoryNameWithOwner\W*([\w.-]+/[\w.-]+)")
_NODE_ID = re.compile(r"\b[A-Z]{1,4}_[A-Za-z0-9_-]{8,}\b")
_REST_REPO = re.compile(r"^repos/(?P<owner>[^/]+)/(?P<repo>[^/]+)/(?P<rest>.+)$")
_OLD_PLACEHOLDER = re.compile(r":(owner|repo|branch)\b")  # gh still fills these in
_PR_URL = re.compile(r"/(?P<owner>[^/]+)/(?P<repo>[^/]+)/pull/\d+")


# ------------------------------------------------------------------ helpers

def _run(argv: Sequence[str], cwd: str, env: Dict[str, str], timeout: int = 30,
         ) -> subprocess.CompletedProcess:
    return subprocess.run(list(argv), cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=timeout, stdin=subprocess.DEVNULL)


def _quiet_env(env: Dict[str, str]) -> Dict[str, str]:
    out = dict(env)
    out.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never", GH_PROMPT_DISABLED="1",
               GH_NO_UPDATE_NOTIFIER="1", NO_COLOR="1")
    return out


def next_on_path(name: str, env: Dict[str, str], skip: Optional[str] = None) -> Optional[str]:
    """The first `name` on env's PATH that is not in the shim folder."""
    skip = os.path.realpath(skip or str(config.caduceus_home() / "shims"))
    for d in env.get("PATH", "").split(os.pathsep):
        if not d or os.path.realpath(d) == skip:
            continue
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return None


def _last_line(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return lines[-1][:200] if lines else "no output"


def _parse_flags(tokens: Sequence[str], spec) -> Tuple[List[str], Dict[str, List[str]], Set[str]]:
    """(positionals, values by long flag, bare flags seen) for a gh command's tokens."""
    by_short = {s: l for s, l in spec if s}
    longs = {l for _, l in spec}
    pos: List[str] = []
    vals: Dict[str, List[str]] = {}
    bare: Set[str] = set()
    i = 0
    while i < len(tokens):
        t = tokens[i]
        i += 1
        if t == "--":
            pos.extend(tokens[i:])
            break
        if t.startswith("--"):
            name, eq, value = t.partition("=")
            if name in longs:
                if not eq:
                    value = tokens[i] if i < len(tokens) else ""
                    i += 1
                vals.setdefault(name, []).append(value)
            else:
                bare.add(name)
            continue
        if t.startswith("-") and len(t) > 1:
            for j, ch in enumerate(t[1:], start=1):
                flag = "-" + ch
                if flag in by_short:
                    value = t[j + 1:]
                    if len(value) > 1 and value[0] == "=":  # gh reads -X=PUT as -X PUT
                        value = value[1:]
                    if not value:
                        value = tokens[i] if i < len(tokens) else ""
                        i += 1
                    vals.setdefault(by_short[flag], []).append(value)
                    break
                bare.add(flag)
            continue
        pos.append(t)
    return pos, vals, bare


def _config_lines(git: Optional[str], pre: Sequence[str], regex: str, cwd: str,
                  env: Dict[str, str]) -> str:
    if not git:
        return ""
    try:
        res = _run([git, *pre, "config", "--get-regexp", regex], cwd, _quiet_env(env), timeout=10)
    except (OSError, subprocess.SubprocessError):
        return ""
    return res.stdout if res.returncode == 0 else ""


_REMOTE_KEYS = r"^(remote\..*\.(url|pushurl|gh-resolved)|url\..*\.(insteadof|pushinsteadof))$"


# --------------------------------------------------------------------- git

def split_git(args: Sequence[str]) -> Tuple[List[str], Optional[str], List[str]]:
    """(global options, subcommand, the rest) of a git command line."""
    i = 0
    while i < len(args):
        a = args[i]
        if a in _GIT_VALUE_OPTS:
            i += 2
            continue
        if a.startswith("-"):
            i += 1
            continue
        return list(args[:i]), a, list(args[i + 1:])
    return list(args), None, []


def judge_git(real: str, args: Sequence[str], cwd: str, env: Dict[str, str]) -> Verdict:
    held = mergehold.holds()
    if not held:
        return ALLOW, ""
    pre, sub, rest = split_git(args)
    for _ in range(5):  # aliases may name aliases
        if sub is None or sub in GIT_BUILTINS:
            break
        res = _run([real, *pre, "config", "--get", f"alias.{sub}"], cwd, _quiet_env(env), 10)
        value = res.stdout.strip() if res.returncode == 0 else ""
        if not value or value.startswith("!"):
            return ALLOW, ""  # not an alias, or a shell alias (not covered: see the docstring)
        words = shlex.split(value)
        if not words:
            return ALLOW, ""
        sub, rest = words[0], words[1:] + rest
    if sub not in GIT_PUSHES:
        return ALLOW, ""
    remotes = _config_lines(real, pre, _REMOTE_KEYS, cwd, env)
    in_sight = mergehold.mentions_held(" ".join(args) + "\n" + remotes, held)
    if not in_sight:
        return ALLOW, ""
    if sub != "push":
        return BLOCK, mergehold.reason(f"git {sub} in a clone of a held repository",
                                       _held_name(remotes + " ".join(args), held))
    return _judge_push(real, pre, rest, cwd, env, held)


def _held_name(text: str, held) -> str:
    low = text.lower()
    for slug in sorted(held):
        if slug != mergehold.EVERYTHING and slug in low:
            return slug
    return "this repository"


def _judge_push(real: str, pre: List[str], rest: List[str], cwd: str, env: Dict[str, str],
                held) -> Verdict:
    keep: List[str] = []
    skip = False
    for a in rest:
        if skip:
            skip = False
            keep.append(a)
            continue
        if a in _PUSH_VALUE_OPTS:
            skip = True
            keep.append(a)
            continue
        if a in _HELP or a in ("-n", "--dry-run"):
            return ALLOW, ""
        if a not in _PUSH_NOISE:
            keep.append(a)
    qenv = _quiet_env(env)
    try:
        res = _run([real, *pre, "push", "--dry-run", "--porcelain", "--no-verify", *keep],
                   cwd, qenv, timeout=60)
    except subprocess.TimeoutExpired:
        return BLOCK, mergehold.reason("caduceus could not check this push (git push "
                                       "--dry-run timed out)", _held_name(" ".join(rest), held))
    named = {f"refs/heads/{b}" for b in mergehold.DEFAULT_BRANCHES}
    heads: Dict[str, Optional[str]] = {}
    url, slug = "", None
    seen = 0
    for line in res.stdout.splitlines():
        if line.startswith("To "):
            url = line[3:].strip()
            slug = mergehold.slug_of(url)
            continue
        parts = line.split("\t")
        if len(parts) < 2 or len(parts[0]) != 1 or ":" not in parts[1]:
            continue
        seen += 1
        flag, dst = parts[0], parts[1].rsplit(":", 1)[1]
        if flag == "=" or not dst.startswith("refs/heads/") or not mergehold.is_held(slug, held):
            continue
        if dst not in named and url not in heads:
            ok, heads[url] = _remote_head(real, pre, url, cwd, qenv)
            if not ok:
                return BLOCK, mergehold.reason(
                    f"caduceus could not tell whether {dst} is the default branch (git ls-remote "
                    "failed)", slug or "this repository")
        if dst in named or dst == heads.get(url):
            verb = "delete" if flag == "-" else "update"
            return BLOCK, mergehold.reason(f"this push would {verb} {dst}", slug or "this repository")
    if res.returncode != 0 and not seen:
        return BLOCK, mergehold.reason(
            "caduceus could not check this push: git push --dry-run failed ("
            + _last_line(res.stderr) + ")", _held_name(" ".join(rest), held))
    return ALLOW, ""


def _remote_head(real: str, pre: List[str], url: str, cwd: str,
                 env: Dict[str, str]) -> Tuple[bool, Optional[str]]:
    """(asked, the ref the remote's HEAD names, or None when it has no default branch yet)."""
    try:
        res = _run([real, *pre, "ls-remote", "--symref", url, "HEAD"], cwd, env, 30)
    except (OSError, subprocess.SubprocessError):
        return False, None
    if res.returncode != 0:
        return False, None
    m = re.search(r"^ref: (\S+)\tHEAD$", res.stdout, re.M)
    return True, m.group(1) if m else None


# ---------------------------------------------------------------------- gh

def _gh_command(args: Sequence[str]) -> List[Tuple[int, str]]:
    """The first two positionals with their indexes, skipping --repo and its value."""
    found: List[Tuple[int, str]] = []
    i = 0
    while i < len(args) and len(found) < 2:
        a = args[i]
        if a in ("-R", "--repo"):
            i += 2
            continue
        if a == "--":
            break
        if not a.startswith("-"):
            found.append((i, a))
        i += 1
    return found


def _gh_alias(real: str, name: str, cwd: str, env: Dict[str, str]) -> Optional[str]:
    try:
        res = _run([real, "alias", "list"], cwd, _quiet_env(env), 15)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in res.stdout.splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip() == name:
            return value.strip().strip("'\"")
    return None


def judge_gh(real: str, args: Sequence[str], cwd: str, env: Dict[str, str]) -> Verdict:
    held = mergehold.holds()
    if not held:
        return ALLOW, ""
    args = list(args)
    for _ in range(3):
        cmd = _gh_command(args)
        if not cmd or cmd[0][1] in GH_BUILTINS:
            break
        value = _gh_alias(real, cmd[0][1], cwd, env)
        if not value or value.startswith("!"):
            return ALLOW, ""  # not an alias; a shell alias runs gh again, through the shim
        i = cmd[0][0]
        args = args[:i] + shlex.split(value) + args[i + 1:]
    cmd = _gh_command(args)
    if len(cmd) >= 2 and cmd[0][1] == "pr" and cmd[1][1] == "merge":
        tokens = [a for k, a in enumerate(args) if k not in (cmd[0][0], cmd[1][0])]
        return _judge_pr_merge(real, args, tokens, cwd, env, held)
    if cmd and cmd[0][1] == "api":
        tokens = [a for k, a in enumerate(args) if k != cmd[0][0]]
        return _judge_api(real, tokens, cwd, env, held)
    return ALLOW, ""


def _gh_in_sight(args: Sequence[str], cwd: str, env: Dict[str, str], held) -> bool:
    git = next_on_path("git", env)
    remotes = _config_lines(git, [], _REMOTE_KEYS, cwd, env)
    return mergehold.mentions_held(" ".join(args) + "\n" + env.get("GH_REPO", "") + "\n"
                                   + remotes, held)


def _judge_pr_merge(real: str, args: List[str], tokens: List[str], cwd: str,
                    env: Dict[str, str], held) -> Verdict:
    pos, vals, bare = _parse_flags(tokens, _MERGE_FLAGS)
    if bare & _HELP or "--disable-auto" in bare:
        return ALLOW, ""
    if not _gh_in_sight(args, cwd, env, held):
        return ALLOW, ""
    view = [real, "pr", "view", *pos[:1]]
    if vals.get("--repo"):
        view += ["--repo", vals["--repo"][-1]]
    view += ["--json", "url", "--jq", ".url"]
    try:
        res = _run(view, cwd, _quiet_env(env), 30)
    except subprocess.TimeoutExpired:
        res = None
    if res is None or res.returncode != 0:
        why = "timed out" if res is None else _last_line(res.stderr)
        return BLOCK, mergehold.reason(
            f"caduceus could not tell which pull request this merges (gh pr view: {why})",
            _held_name(" ".join(args) + env.get("GH_REPO", ""), held))
    url = res.stdout.strip()
    m = _PR_URL.search(url)
    slug = f"{m['owner']}/{m['repo']}".lower() if m else None
    if m is None or mergehold.is_held(slug, held):
        return BLOCK, mergehold.reason(f"gh pr merge would merge {url or 'an unknown pull request'}",
                                       slug or "this repository")
    return ALLOW, ""


def _current_branch(cwd: str, env: Dict[str, str]) -> Optional[str]:
    git = next_on_path("git", env)
    if not git:
        return None
    try:
        res = _run([git, "symbolic-ref", "--short", "HEAD"], cwd, _quiet_env(env), 10)
    except (OSError, subprocess.SubprocessError):
        return None
    return (res.stdout.strip() or None) if res.returncode == 0 else None


def _fill_branch(text: str, cwd: str, env: Dict[str, str]) -> Optional[str]:
    """`text` with gh's {branch} filled in; None when there is no current branch to use."""
    if "{branch}" not in text:
        return text
    current = _current_branch(cwd, env)
    return None if current is None else text.replace("{branch}", current)


def _branch_field(vals: Dict[str, List[str]], cwd: str, env: Dict[str, str]) -> Optional[str]:
    """The `branch` the request body names, read the way gh reads it: --raw-field is literal,
    --field takes @file and placeholders. None when it names none, or none we can read."""
    for v in vals.get("--raw-field", []):
        key, _, value = v.partition("=")
        if key == "branch":
            return value
    for v in vals.get("--field", []):
        key, _, value = v.partition("=")
        if key == "branch":
            if value.startswith("@"):
                return _read_arg_file(value[1:], cwd)
            return _fill_branch(_OLD_PLACEHOLDER.sub(r"{\1}", value), cwd, env)
    return None


def _read_arg_file(value: str, cwd: str) -> Optional[str]:
    """@file or --input file contents; None for stdin or an unreadable file."""
    if value in ("-", ""):
        return None
    try:
        return Path(cwd, value).expanduser().read_text()
    except (OSError, UnicodeDecodeError):
        return None


def _judge_api(real: str, tokens: List[str], cwd: str, env: Dict[str, str], held) -> Verdict:
    pos, vals, bare = _parse_flags(tokens, _API_FLAGS)
    if bare & _HELP or not pos:
        return ALLOW, ""
    endpoint = pos[0]
    fields = vals.get("--raw-field", []) + vals.get("--field", [])
    inputs = vals.get("--input", [])
    method = (vals["--method"][-1].upper() if vals.get("--method")
              else "POST" if fields or inputs else "GET")
    if endpoint.strip("/") == "graphql":
        return _judge_graphql(real, inputs, vals, cwd, env, held)
    if method in ("GET", "HEAD"):
        return ALLOW, ""
    path = re.sub(r"^https?://[^/]+/", "", endpoint).lstrip("/").split("?", 1)[0]
    if path.startswith("api/v3/"):
        path = path[len("api/v3/"):]
    path = unquote(_OLD_PLACEHOLDER.sub(r"{\1}", path))  # GitHub decodes ma%69n to main
    m = _REST_REPO.match(path)
    if not m:
        return ALLOW, ""
    what, branch = _rest_write(m["rest"], method, vals, cwd, env)
    if what is None:
        return ALLOW, ""
    owner, repo = m["owner"], m["repo"]
    if "{" in owner or "{" in repo:
        try:
            res = _run([real, "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
                       cwd, _quiet_env(env), 30)
            name = res.stdout.strip() if res.returncode == 0 else ""
        except subprocess.TimeoutExpired:
            name = ""
        if "/" not in name:
            if _gh_in_sight(tokens, cwd, env, held):
                return BLOCK, mergehold.reason(f"caduceus could not tell which repository "
                                               f"this API call ({what}) is for", "this repository")
            return ALLOW, ""
        o, r = name.split("/", 1)
        owner = o if owner == "{owner}" else owner
        repo = r if repo == "{repo}" else repo
    slug = f"{owner}/{repo}".lower()
    if not mergehold.is_held(slug, held):
        return ALLOW, ""
    if branch is not None and branch not in mergehold.DEFAULT_BRANCHES:
        default = _default_branch(real, slug, cwd, env)
        if default is None:
            return BLOCK, mergehold.reason(f"caduceus could not tell whether {branch} is the "
                                           "default branch (gh repo view failed)", slug)
        if branch != default:
            return ALLOW, ""
    return BLOCK, mergehold.reason(f"this API call would {what}", slug)


def _default_branch(real: str, slug: str, cwd: str, env: Dict[str, str]) -> Optional[str]:
    try:
        res = _run([real, "repo", "view", slug, "--json", "defaultBranchRef", "--jq",
                    ".defaultBranchRef.name"], cwd, _quiet_env(env), 30)
    except (OSError, subprocess.SubprocessError):
        return None
    return (res.stdout.strip() or None) if res.returncode == 0 else None


def _body_branch(value: str, cwd: str) -> Optional[str]:
    """The branch a JSON --input body names; None when it names none or cannot be read."""
    body = _read_arg_file(value, cwd)
    try:
        data = json.loads(body) if body else None
    except ValueError:
        return None
    branch = data.get("branch") if isinstance(data, dict) else None
    return branch if isinstance(branch, str) else None


def _rest_write(rest: str, method: str, vals: Dict[str, List[str]], cwd: str,
                env: Dict[str, str]) -> Tuple[Optional[str], Optional[str]]:
    """(what the call would do, the branch it names). No branch: it stops whatever the branch."""
    rest = rest.rstrip("/")
    if re.fullmatch(r"pulls/\d+/merge", rest) and method == "PUT":
        return "merge a pull request", None
    if rest == "merges" and method == "POST":
        return "merge a branch", None
    m = re.fullmatch(r"git/refs/heads/(.+)", rest)
    if m:
        branch = _fill_branch(m.group(1), cwd, env)
        return f"move or delete {branch or m.group(1)}", branch
    if rest.startswith("contents/") and method in ("PUT", "DELETE"):
        inputs = vals.get("--input", [])
        # With --input the file is the whole body, and gh moves the fields to the query string.
        branch = _body_branch(inputs[-1], cwd) if inputs else _branch_field(vals, cwd, env)
        if branch is not None:
            branch = re.sub(r"^refs/heads/", "", branch.strip()) or None
        return "commit to the default branch", branch
    return None, None


def _judge_graphql(real: str, inputs, vals, cwd: str, env: Dict[str, str],
                   held) -> Verdict:
    texts: List[str] = []
    for flag in ("--raw-field", "--field"):
        for v in vals.get(flag, []):
            _, _, value = v.partition("=")
            if flag == "--field" and value.startswith("@"):
                body = _read_arg_file(value[1:], cwd)
                texts.append(body if body is not None else "\0unreadable")
            else:
                texts.append(value)
    for value in inputs:
        body = _read_arg_file(value, cwd)
        texts.append(body if body is not None else "\0unreadable")
    text = "\n".join(texts)
    unreadable = "\0unreadable" in text
    if not unreadable and not _GQL_WRITE.search(text):
        return ALLOW, ""
    repos = {n.lower() for n in _GQL_NAME.findall(text)}
    ids = sorted(set(_NODE_ID.findall(text)))
    if ids:
        repos |= _resolve_nodes(real, ids, cwd, env) or set()
    if unreadable and not repos:
        if not _gh_in_sight([], cwd, env, held):
            return ALLOW, ""
        return BLOCK, mergehold.reason("caduceus could not read this GraphQL request "
                                       "(stdin or an unreadable file) in a held clone",
                                       "this repository")
    if not repos:
        return BLOCK, mergehold.reason("this GraphQL mutation merges or writes a ref, and "
                                       "caduceus could not tell its repository", "it")
    hit = sorted(r for r in repos if mergehold.is_held(r, held))
    if hit:
        return BLOCK, mergehold.reason("this GraphQL mutation merges or writes a ref", hit[0])
    return ALLOW, ""


def _resolve_nodes(real: str, ids: List[str], cwd: str, env: Dict[str, str]) -> Optional[Set[str]]:
    quoted = ",".join(f'"{i}"' for i in ids)  # ids match _NODE_ID: no quotes inside
    query = ("query{nodes(ids:[" + quoted + "]){__typename "
             "... on PullRequest{repository{nameWithOwner}} "
             "... on Repository{nameWithOwner} "
             "... on Ref{repository{nameWithOwner}} "
             "... on Commit{repository{nameWithOwner}}}}")
    try:
        res = _run([real, "api", "graphql", "-f", f"query={query}"], cwd, _quiet_env(env), 30)
        data = json.loads(res.stdout) if res.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    found: Set[str] = set()
    for node in ((data or {}).get("data") or {}).get("nodes") or []:
        if not isinstance(node, dict):
            continue
        name = node.get("nameWithOwner") or (node.get("repository") or {}).get("nameWithOwner")
        if isinstance(name, str):
            found.add(name.lower())
    return found


# -------------------------------------------------------------------- entry

def judge(tool: str, real: str, args: Sequence[str], cwd: str, env: Dict[str, str]) -> Verdict:
    if tool == "git":
        return judge_git(real, args, cwd, env)
    if tool == "gh":
        return judge_gh(real, args, cwd, env)
    return ALLOW, ""


def _log(tool: str, args: Sequence[str], cwd: str, why: str) -> None:
    event = {"ts": time.time(), "action": "block", "rule": "merge-hold", "via": "shim",
             "cmd": " ".join([tool, *args])[:300], "cwd": cwd, "reason": why[:300]}
    try:
        with open(config.guard_log_path(), "a") as f:
            f.write(json.dumps(event) + "\n")
    except OSError:
        pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) < 2 or argv[0] not in ("git", "gh"):
        print("usage: python -m caduceus.shim git|gh <real binary> [args...]", file=sys.stderr)
        return 2
    tool, real, args = argv[0], argv[1], argv[2:]
    cwd, env = os.getcwd(), dict(os.environ)
    try:
        code, why = judge(tool, real, args, cwd, env)
    except Exception as e:  # a broken check stops only what may touch a held repository
        try:
            held = mergehold.holds()
            risky = bool(held) and (
                mergehold.mentions_held(" ".join(args) + env.get("GH_REPO", ""), held)
                or mergehold.mentions_held(_config_lines(next_on_path("git", env), [],
                                                         _REMOTE_KEYS, cwd, env), held))
        except Exception:
            risky = True
        code, why = (BLOCK, mergehold.reason(f"the caduceus check failed ({e!r})",
                                             "a held repository")) if risky else (ALLOW, "")
    if code != ALLOW:
        print(why, file=sys.stderr)
        _log(tool, args, cwd, why)
    return code


if __name__ == "__main__":
    sys.exit(main())
