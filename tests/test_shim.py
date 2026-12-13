"""gh and git shims for the merge hold (caduceus/shim.py, caduceus/shiminstall.py).

git is real: clones push to bare repositories under remotes/<owner>/<repo>.git, so a
dry run answers the way GitHub's would. gh is a stand-in that resolves pull requests
and nodes from environment variables, since the shim relies on gh for that.
"""
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from caduceus import config, shim, shiminstall

HELD = "abouchard11/example-site"
FREE = "abouchard11/other-app"
GIT = shutil.which("git")

FAKE_GH = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
with open(os.environ["FAKE_GH_LOG"], "a") as f:
    f.write(" ".join(a) + "\n")
def val(flag):
    return a[a.index(flag) + 1] if flag in a else None
if os.environ.get("FAKE_GH_FAIL"):
    sys.stderr.write("could not resolve to a pull request\n"); sys.exit(1)
if a[:2] == ["pr", "view"]:
    sel = a[2] if len(a) > 2 and not a[2].startswith("-") else "7"
    if sel.startswith("https://"):
        print(sel)
    else:
        repo = val("--repo") or os.environ.get("GH_REPO") or os.environ.get("FAKE_GH_DEFAULT")
        print(f"https://github.com/{repo}/pull/{sel}")
elif a[:2] == ["repo", "view"] and "defaultBranchRef" in a:
    if os.environ.get("FAKE_GH_NO_BRANCH"):
        sys.stderr.write("HTTP 502\n"); sys.exit(1)
    print(os.environ.get("FAKE_GH_BRANCH", "main"))
elif a[:2] == ["repo", "view"]:
    print(os.environ.get("GH_REPO") or os.environ.get("FAKE_GH_DEFAULT", ""))
elif a[:2] == ["alias", "list"]:
    print(os.environ.get("FAKE_GH_ALIASES", ""))
elif a[:2] == ["api", "graphql"] and "nodes(ids:" in " ".join(a):
    nodes = json.loads(os.environ.get("FAKE_GH_NODES", "{}"))
    q = " ".join(a)
    found = [{"__typename": "PullRequest", "repository": {"nameWithOwner": v}}
             for k, v in nodes.items() if k in q]
    print(json.dumps({"data": {"nodes": found}}))
else:
    print("FAKE-GH " + " ".join(a))
'''


def run(*args, cwd=None, env=None, check=True):
    return subprocess.run([str(a) for a in args], cwd=cwd, env=env, check=check,
                          capture_output=True, text=True)


@pytest.fixture
def env(tmp_path):
    gc = tmp_path / "gitconfig"
    gc.write_text("[user]\n\tname = T\n\temail = t@example.com\n[init]\n\tdefaultBranch = main\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(FAKE_GH.replace("/usr/bin/env python3", sys.executable))
    gh.chmod(0o755)
    e = dict(os.environ)
    e.update(GIT_CONFIG_GLOBAL=str(gc), GIT_CONFIG_NOSYSTEM="1",
             FAKE_GH_LOG=str(tmp_path / "gh.log"), PATH=f"{bin_dir}:{os.environ['PATH']}")
    e.pop("GH_REPO", None)
    (tmp_path / "gh.log").write_text("")
    return e


@pytest.fixture
def hold():
    config.merge_hold_path().write_text(f"# held\n{HELD}\n")


def make_clone(tmp_path, env, slug, name):
    bare = tmp_path / "remotes" / f"{slug}.git"
    bare.parent.mkdir(parents=True, exist_ok=True)
    run(GIT, "init", "-q", "--bare", "-b", "main", bare, env=env)
    work = tmp_path / name
    run(GIT, "clone", "-q", bare, work, env=env)
    run(GIT, "-C", work, "commit", "-q", "--allow-empty", "-m", "init", env=env)
    run(GIT, "-C", work, "push", "-q", "-u", "origin", "main", env=env)
    return work


def commit(work, env, msg="change"):
    run(GIT, "-C", work, "commit", "-q", "--allow-empty", "-m", msg, env=env)


@pytest.fixture
def held(tmp_path, env):
    work = make_clone(tmp_path, env, HELD, "example-site")
    commit(work, env)
    return work


@pytest.fixture
def free(tmp_path, env):
    work = make_clone(tmp_path, env, FREE, "other-app")
    commit(work, env)
    return work


def git_verdict(args, cwd, env):
    return shim.judge_git(GIT, args, str(cwd), env)[0]


def gh_verdict(args, cwd, env, **extra):
    e = dict(env, **extra)
    return shim.judge_gh(shutil.which("gh", path=e["PATH"]), args, str(cwd), e)[0]


B, A = shim.BLOCK, shim.ALLOW


# ---------------------------------------------------------------- git push

@pytest.mark.parametrize("args", [
    ["push", "origin", "main"],
    ["push", "origin", "HEAD"],
    ["push"],
    ["push", "--force-with-lease", "origin", "main"],
    ["push", "--all", "origin"],
    ["push", "--mirror", "origin"],
    ["push", "-q", "origin", "main"],
    ["push", "origin", "+main"],
])
def test_push_to_main_of_held_repo_stops(hold, held, env, args):
    assert git_verdict(args, held, env) == B


def test_push_from_a_branch_to_main_stops(hold, held, env):
    run(GIT, "-C", held, "switch", "-q", "-c", "feat", env=env)
    commit(held, env)
    assert git_verdict(["push", "origin", "HEAD:main"], held, env) == B
    assert git_verdict(["push", "origin", "feat:refs/heads/main"], held, env) == B
    assert git_verdict(["push", "origin", "feat"], held, env) == A
    assert git_verdict(["push", "-u", "origin", "HEAD"], held, env) == A


def test_switching_away_does_not_fool_it(hold, held, env):
    (held / "README.md").write_text("x")
    run(GIT, "-C", held, "add", "README.md", env=env)
    commit(held, env)
    run(GIT, "-C", held, "checkout", "README.md", env=env)  # a file, not a branch
    assert git_verdict(["push", "origin", "HEAD"], held, env) == B


def test_deleting_main_stops(hold, held, env):
    assert git_verdict(["push", "--delete", "origin", "main"], held, env) == B
    assert git_verdict(["push", "origin", ":main"], held, env) == B


def test_default_branch_is_asked_of_the_remote(hold, held, env, tmp_path):
    """The default branch has another name, and the clone has no record of it."""
    bare = tmp_path / "remotes" / f"{HELD}.git"
    run(GIT, "-C", held, "switch", "-q", "-c", "develop", env=env)
    run(GIT, "-C", held, "push", "-q", "origin", "develop", env=env)
    run(GIT, "--git-dir", bare, "symbolic-ref", "HEAD", "refs/heads/develop", env=env)
    run(GIT, "-C", held, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD", env=env, check=False)
    commit(held, env)
    assert git_verdict(["push", "origin", "develop"], held, env) == B
    assert git_verdict(["push", "origin", "HEAD:feature"], held, env) == A


def test_another_remotes_default_branch_does_not_count(hold, held, env, tmp_path):
    other = tmp_path / "remotes" / f"{FREE}.git"
    make_clone(tmp_path, env, FREE, "other-app")
    run(GIT, "--git-dir", other, "branch", "develop", "main", env=env)
    run(GIT, "--git-dir", other, "symbolic-ref", "HEAD", "refs/heads/develop", env=env)
    run(GIT, "-C", held, "remote", "add", "fork", other, env=env)
    run(GIT, "-C", held, "fetch", "-q", "fork", env=env)
    run(GIT, "-C", held, "remote", "set-head", "fork", "develop", env=env)
    assert git_verdict(["push", "origin", "HEAD:develop"], held, env) == A


def test_tag_named_main_passes(hold, held, env):
    run(GIT, "-C", held, "tag", "main", env=env)
    assert git_verdict(["push", "origin", "refs/tags/main"], held, env) == A
    assert git_verdict(["push", "origin", "tag", "main"], held, env) == A


def test_up_to_date_main_passes(hold, tmp_path, env):
    work = make_clone(tmp_path, env, HELD, "fresh")
    assert git_verdict(["push", "origin", "main"], work, env) == A


def test_dry_run_and_help_pass(hold, held, env):
    assert git_verdict(["push", "-n", "origin", "main"], held, env) == A
    assert git_verdict(["push", "--dry-run", "origin", "main"], held, env) == A
    assert git_verdict(["push", "--help"], held, env) == A


def test_dash_c_from_elsewhere(hold, held, env, tmp_path):
    assert git_verdict(["-C", str(held), "push", "origin", "main"], tmp_path, env) == B


def test_alias_is_expanded(hold, held, env):
    assert git_verdict(["-c", "alias.p=push", "p", "origin", "main"], held, env) == B
    assert git_verdict(["-c", "alias.up=push origin", "up", "main"], held, env) == B
    assert git_verdict(["-c", "alias.s=status", "s"], held, env) == A


def test_unheld_repo_passes(hold, free, env):
    assert git_verdict(["push", "origin", "main"], free, env) == A


def test_push_url_decides(hold, free, env, tmp_path):
    make_clone(tmp_path, env, HELD, "example-site")
    held_bare = tmp_path / "remotes" / f"{HELD}.git"
    run(GIT, "-C", free, "remote", "set-url", "--push", "origin", held_bare, env=env)
    assert git_verdict(["push", "origin", "main"], free, env) == B


def test_push_to_a_url(hold, free, env, tmp_path):
    make_clone(tmp_path, env, HELD, "example-site")
    held_bare = tmp_path / "remotes" / f"{HELD}.git"
    assert git_verdict(["push", str(held_bare), "main"], free, env) == B


def test_push_to_another_remote_from_a_held_clone(hold, held, env, tmp_path):
    make_clone(tmp_path, env, FREE, "other-app")
    run(GIT, "-C", held, "remote", "add", "fork", tmp_path / "remotes" / f"{FREE}.git", env=env)
    assert git_verdict(["push", "fork", "main"], held, env) == A


def test_unreachable_held_remote_stops(hold, held, env):
    run(GIT, "-C", held, "remote", "set-url", "origin", f"/nonexistent/{HELD}.git", env=env)
    assert git_verdict(["push", "origin", "feature"], held, env) == B


def test_send_pack_stops(hold, held, env):
    assert git_verdict(["send-pack", "origin", "main"], held, env) == B


def test_other_commands_pass(hold, held, env):
    for args in (["status"], ["commit", "-m", "push"], ["log", "--grep", "push"], ["fetch"]):
        assert git_verdict(args, held, env) == A


def test_no_list_lets_everything_through(held, env):
    assert git_verdict(["push", "origin", "main"], held, env) == A


def test_unreadable_list_holds_everything(free, env):
    config.merge_hold_path().mkdir()
    assert git_verdict(["push", "origin", "main"], free, env) == B


# ------------------------------------------------------------------ gh

def gh_calls(env):
    return Path(env["FAKE_GH_LOG"]).read_text().splitlines()


@pytest.mark.parametrize("args", [
    ["pr", "merge", "56", "--repo", HELD, "--squash"],
    ["-R", HELD, "pr", "merge", "56"],
    ["pr", "--repo", HELD, "merge", "56"],
    ["pr", "merge", "56", f"--repo={HELD}", "--auto"],
    ["pr", "merge", "56", "-R", f"github.com/{HELD}"],
    ["pr", "merge", "56", "--repo", HELD, "--body", "-h"],
    ["pr", "merge", "56", "--repo", HELD, "-t", "--help"],
])
def test_pr_merge_in_held_repo_stops(hold, env, tmp_path, args):
    assert gh_verdict(args, tmp_path, env) == B


def test_pr_merge_elsewhere_passes_without_asking_gh(hold, env, tmp_path):
    assert gh_verdict(["pr", "merge", "12", "--repo", FREE, "--squash"], tmp_path, env) == A
    assert gh_calls(env) == []


def test_help_and_disable_auto_pass(hold, env, tmp_path):
    assert gh_verdict(["pr", "merge", "--help"], tmp_path, env) == A
    assert gh_verdict(["pr", "merge", "56", "--disable-auto", "-R", HELD], tmp_path, env) == A


def test_pr_url_wins_over_gh_repo(hold, env, tmp_path):
    url = f"https://github.com/{FREE}/pull/3"
    assert gh_verdict(["pr", "merge", url], tmp_path, env, GH_REPO=HELD) == A
    assert gh_verdict(["pr", "merge", "3"], tmp_path, env, GH_REPO=HELD) == B


def test_clone_decides_with_no_flags(hold, held, free, env):
    assert gh_verdict(["pr", "merge", "56"], held, env, FAKE_GH_DEFAULT=HELD) == B
    assert gh_verdict(["pr", "merge", "12", "--repo", FREE], held, env) == A
    assert gh_verdict(["pr", "merge", "12"], free, env, FAKE_GH_DEFAULT=FREE) == A


def test_unresolvable_pr_in_held_clone_stops(hold, held, env):
    assert gh_verdict(["pr", "merge", "56"], held, env, FAKE_GH_FAIL="1") == B


def test_gh_alias_is_expanded(hold, env, tmp_path):
    assert gh_verdict(["pm", "56", "--repo", HELD], tmp_path, env, FAKE_GH_ALIASES="pm: pr merge") == B
    assert gh_verdict(["pm", "56", "--repo", HELD], tmp_path, env,
                      FAKE_GH_ALIASES="pm: '!gh pr merge'") == A  # runs gh again, through the shim


@pytest.mark.parametrize("args", [
    ["api", "-X", "PUT", f"repos/{HELD}/pulls/56/merge"],
    ["api", "--method", "put", f"repos/{HELD}/pulls/56/merge", "-f", "merge_method=squash"],
    ["api", f"https://api.github.com/repos/{HELD}/pulls/3/merge", "-X", "PUT"],
    ["api", "-X", "POST", f"repos/{HELD}/merges", "-f", "base=main", "-f", "head=x"],
    ["api", "-X", "PATCH", f"repos/{HELD}/git/refs/heads/main", "-f", "sha=abc"],
    ["api", "-X", "DELETE", f"repos/{HELD}/git/refs/heads/main"],
    ["api", "-X", "PUT", f"repos/{HELD}/contents/a.md", "-f", "message=x", "-f", "content=eA=="],
    ["api", "-X", "PUT", f"repos/{HELD}/contents/a.md", "-f", "branch=main", "-f", "content=eA=="],
])
def test_api_writes_to_held_repo_stop(hold, env, tmp_path, args):
    assert gh_verdict(args, tmp_path, env) == B


@pytest.mark.parametrize("args", [
    ["api", f"repos/{HELD}/pulls/56"],
    ["api", f"repos/{HELD}/pulls/56/merge"],
    ["api", "-X", "PUT", f"repos/{FREE}/pulls/1/merge"],
    ["api", "-X", "PATCH", f"repos/{HELD}/git/refs/heads/feature", "-f", "sha=abc"],
    ["api", "-X", "PUT", f"repos/{HELD}/contents/a.md", "-f", "branch=content/week-6"],
    ["api", "-X", "POST", f"repos/{HELD}/issues/3/comments", "-f", "body=ready to merge"],
])
def test_api_reads_and_other_writes_pass(hold, env, tmp_path, args):
    assert gh_verdict(args, tmp_path, env) == A


@pytest.mark.parametrize("args", [
    ["api", "-X", "PATCH", f"repos/{HELD}/git/refs/heads/develop", "-f", "sha=abc"],
    ["api", "-X", "DELETE", f"repos/{HELD}/git/refs/heads/develop"],
    ["api", "-X", "PUT", f"repos/{HELD}/contents/a.md", "-f", "branch=develop", "-f", "content=eA=="],
])
def test_api_asks_which_branch_is_the_default(hold, env, tmp_path, args):
    assert gh_verdict(args, tmp_path, env, FAKE_GH_BRANCH="develop") == B
    assert gh_verdict(args, tmp_path, env, FAKE_GH_BRANCH="main") == A
    assert gh_verdict(args, tmp_path, env, FAKE_GH_NO_BRANCH="1") == B  # cannot tell: stop


def test_api_does_not_ask_about_unheld_repos(hold, env, tmp_path):
    args = ["api", "-X", "PATCH", f"repos/{FREE}/git/refs/heads/develop", "-f", "sha=abc"]
    assert gh_verdict(args, tmp_path, env) == A
    assert gh_calls(env) == []


def test_api_placeholders_are_filled_by_gh(hold, env, tmp_path):
    args = ["api", "-X", "PUT", "repos/{owner}/{repo}/pulls/56/merge"]
    assert gh_verdict(args, tmp_path, env, FAKE_GH_DEFAULT=HELD) == B
    assert gh_verdict(args, tmp_path, env, FAKE_GH_DEFAULT=FREE) == A


@pytest.mark.parametrize("args", [
    ["api", "-X=PUT", f"repos/{HELD}/pulls/56/merge"],
    ["api", "-iX=PUT", f"repos/{HELD}/pulls/56/merge"],
    ["api", "-X=PUT", f"repos/{HELD}/contents/a.md", "-f=branch=main", "-f=content=eA=="],
])
def test_api_short_flags_with_an_equals_sign(hold, env, tmp_path, args):
    """gh reads -X=PUT as PUT."""
    assert gh_verdict(args, tmp_path, env) == B


@pytest.mark.parametrize("flag", [[f"--repo={HELD}"], ["--repo", HELD], [f"-R={HELD}"],
                                  [f"-R{HELD}"], ["-sR", HELD]])
def test_repo_flag_wins_over_the_clone_it_runs_in(hold, env, tmp_path, flag):
    """From a clone of another repository, the named one is what gh would merge in."""
    work = make_clone(tmp_path, env, FREE, "free-app")
    assert parsed_repo(flag) == HELD
    assert gh_verdict(["pr", "merge", "56", *flag], work, env) == B
    assert gh_verdict(["pr", "merge", *flag, "56"], work, env) == B


def parsed_repo(flag):
    return shim._parse_flags(["56", *flag], shim._MERGE_FLAGS)[1]["--repo"][-1]


def test_api_colon_placeholders_are_filled_too(hold, env, tmp_path):
    """gh still accepts the older :owner/:repo form."""
    args = ["api", "-X", "PUT", "repos/:owner/:repo/pulls/56/merge"]
    assert gh_verdict(args, tmp_path, env, FAKE_GH_DEFAULT=HELD) == B
    assert gh_verdict(args, tmp_path, env, FAKE_GH_DEFAULT=FREE) == A


CONTENTS = ["api", "-X", "PUT", f"repos/{HELD}/contents/a.md", "-f", "content=eA=="]


@pytest.mark.parametrize("args", [
    ["api", "-X", "PATCH", f"repos/{HELD}/git/refs/heads/{{branch}}", "-f", "sha=abc"],
    ["api", "-X", "PATCH", f"repos/{HELD}/git/refs/heads/:branch", "-f", "sha=abc"],
    CONTENTS + ["-F", "branch={branch}"],
    CONTENTS + ["-F", "branch=:branch"],
])
def test_api_branch_placeholder_is_the_current_branch(hold, held, env, tmp_path, args):
    assert gh_verdict(args, held, env) == B  # on main
    run(GIT, "-C", held, "switch", "-q", "-c", "feature", env=env)
    assert gh_verdict(args, held, env) == A
    assert gh_verdict(args, tmp_path, env) == B  # no clone: cannot tell


def test_api_raw_field_is_not_expanded(hold, held, env):
    assert gh_verdict(CONTENTS + ["-f", "branch={branch}"], held, env) == A


def test_api_branch_read_from_a_file(hold, env, tmp_path):
    (tmp_path / "main.txt").write_text("main\n")
    (tmp_path / "feature.txt").write_text("feature")
    assert gh_verdict(CONTENTS + ["-F", "branch=@main.txt"], tmp_path, env) == B
    assert gh_verdict(CONTENTS + ["-F", "branch=@feature.txt"], tmp_path, env) == A
    assert gh_verdict(CONTENTS + ["-F", "branch=@-"], tmp_path, env) == B
    assert gh_verdict(CONTENTS + ["-F", "branch=@missing.txt"], tmp_path, env) == B


@pytest.mark.parametrize("args", [
    ["api", "-X", "PATCH", f"repos/{HELD}/git/refs/heads/ma%69n", "-f", "sha=abc"],
    ["api", "-X", "PATCH", f"repos/{HELD}/git/refs%2Fheads%2Fmain", "-f", "sha=abc"],
    ["api", "-X", "PUT", f"repos/{HELD.replace('/', '%2F')}/pulls/56/merge"],
    CONTENTS + ["-f", "branch=refs/heads/main"],
])
def test_api_other_spellings_of_main(hold, env, tmp_path, args):
    assert gh_verdict(args, tmp_path, env) == B


def test_api_input_body_decides_the_branch(hold, env, tmp_path):
    """With --input, gh sends -f fields as the query string, not in the body."""
    (tmp_path / "none.json").write_text('{"message": "x"}')
    (tmp_path / "feature.json").write_text('{"message": "x", "branch": "feature"}')
    put = ["api", "-X", "PUT", f"repos/{HELD}/contents/a.md"]
    assert gh_verdict(put + ["--input", "none.json", "-f", "branch=feature"], tmp_path, env) == B
    assert gh_verdict(put + ["--input", "feature.json"], tmp_path, env) == A


MUTATION = 'mutation { mergePullRequest(input:{pullRequestId:"PR_kwDOabc123456"}) { clientMutationId } }'


def test_graphql_merge_is_judged_by_its_node(hold, env, tmp_path):
    args = ["api", "graphql", "-f", f"query={MUTATION}"]
    assert gh_verdict(args, tmp_path, env, FAKE_GH_NODES=json.dumps({"PR_kwDOabc123456": HELD})) == B
    assert gh_verdict(args, tmp_path, env, FAKE_GH_NODES=json.dumps({"PR_kwDOabc123456": FREE})) == A
    assert gh_verdict(args, tmp_path, env, FAKE_GH_NODES="{}") == B  # cannot tell: stop


def test_graphql_from_a_file(hold, env, tmp_path):
    (tmp_path / "q.graphql").write_text(MUTATION)
    args = ["api", "graphql", "-F", "query=@q.graphql"]
    assert gh_verdict(args, tmp_path, env, FAKE_GH_NODES=json.dumps({"PR_kwDOabc123456": HELD})) == B


def test_graphql_commit_by_name(hold, env, tmp_path):
    q = ('mutation { createCommitOnBranch(input:{branch:{repositoryNameWithOwner:"%s",'
         'branchName:"main"}, message:{headline:"x"}, expectedHeadOid:"abc"}) { commit { oid } } }' % HELD)
    assert gh_verdict(["api", "graphql", "-f", f"query={q}"], tmp_path, env) == B


def test_graphql_query_passes(hold, env, tmp_path):
    q = "query { viewer { login } } # mergePullRequest is not called"
    assert gh_verdict(["api", "graphql", "-f", f"query={q}"], tmp_path, env) == A


def test_other_gh_commands_pass(hold, env, held):
    for args in (["pr", "list"], ["pr", "create", "--fill"], ["pr", "comment", "56", "-b", "ready"],
                 ["repo", "view"], ["pr", "checks", "56", "--repo", HELD]):
        assert gh_verdict(args, held, env) == A


# ------------------------------------------------------------- end to end

@pytest.fixture
def shims(env, tmp_path):
    shiminstall.install(write=True, py=sys.executable, plist=tmp_path / "none.plist")
    sdir = shiminstall.shim_dir()
    e = dict(env, PATH=f"{sdir}:{env['PATH']}")
    return sdir, e


def test_shimmed_git_stops_a_push_to_main(hold, held, shims, tmp_path):
    _, e = shims
    res = run("git", "push", "origin", "main", cwd=held, env=e, check=False)
    assert res.returncode == 1 and "merge-hold" in res.stderr
    remote_main = run(GIT, "--git-dir", tmp_path / "remotes" / f"{HELD}.git", "rev-parse", "main", env=e).stdout
    assert remote_main != run(GIT, "-C", held, "rev-parse", "main", env=e).stdout
    log = config.guard_log_path().read_text()
    assert '"via": "shim"' in log


def test_shimmed_git_pushes_a_branch(hold, held, shims):
    _, e = shims
    run("git", "switch", "-q", "-c", "feat", cwd=held, env=e)
    res = run("git", "push", "-q", "origin", "feat", cwd=held, env=e, check=False)
    assert res.returncode == 0, res.stderr


def test_shimmed_git_fast_path_and_alias(hold, held, shims):
    _, e = shims
    assert run("git", "status", "--short", cwd=held, env=e).returncode == 0
    res = run("git", "-c", "alias.p=push", "p", "origin", "main", cwd=held, env=e, check=False)
    assert res.returncode == 1 and "merge-hold" in res.stderr


def test_shimmed_gh(hold, shims, tmp_path):
    _, e = shims
    res = run("gh", "pr", "merge", "56", "--repo", HELD, "--squash", cwd=tmp_path, env=e, check=False)
    assert res.returncode == 1 and "merge-hold" in res.stderr
    res = run("gh", "pr", "list", cwd=tmp_path, env=e)
    assert res.stdout.startswith("FAKE-GH pr list")


def test_shim_folder_twice_on_path(hold, held, shims):
    sdir, e = shims
    e = dict(e, PATH=f"{sdir}:{sdir}:{e['PATH']}")
    assert run("git", "status", cwd=held, env=e).returncode == 0


def test_no_real_binary(shims, tmp_path):
    sdir, e = shims
    res = run(sdir / "gh", "pr", "list", cwd=tmp_path, env=dict(e, PATH=f"{sdir}:/nonexistent"),
              check=False)
    assert res.returncode == 127 and "no gh on PATH" in res.stderr


def test_broken_python_stops_only_the_checked_commands(hold, held, env, tmp_path):
    shiminstall.install(write=True, py="/nonexistent/python3", plist=tmp_path / "none.plist")
    e = dict(env, PATH=f"{shiminstall.shim_dir()}:{env['PATH']}")
    res = run("git", "push", "origin", "main", cwd=held, env=e, check=False)
    assert res.returncode == 127 and "could not run" in res.stderr
    assert run("git", "status", cwd=held, env=e).returncode == 0


# ------------------------------------------------------------- installer

ENTRY = "/home/x/.caduceus/hermes-path.sh"
DEFAULTS = list(shiminstall.HERMES_DEFAULT_INIT)

PROFILE_LIKE = textwrap.dedent("""\
    model: x
    terminal:
      backend: local
      cwd: .
      timeout: 1800
    # a comment between blocks
    browser:
      headed: true
    """)


def test_init_files_added_to_terminal_block():
    out = shiminstall.ensure_init_files(PROFILE_LIKE, ENTRY)
    assert shiminstall.read_init_files(out) == DEFAULTS + [ENTRY]
    assert "  backend: local" in out and "# a comment between blocks" in out
    assert out.index("shell_init_files") < out.index("browser:")
    assert shiminstall.ensure_init_files(out, ENTRY) == out


def test_init_files_without_terminal_block():
    out = shiminstall.ensure_init_files("model: x\n", ENTRY)
    assert shiminstall.read_init_files(out) == DEFAULTS + [ENTRY]


def test_init_files_keep_an_existing_list():
    text = "terminal:\n    backend: local\n    shell_init_files:\n    - ~/.zshenv\n    timeout: 3\n"
    out = shiminstall.ensure_init_files(text, ENTRY)
    assert shiminstall.read_init_files(out) == ["~/.zshenv", ENTRY]
    assert "    timeout: 3" in out


def test_init_files_flow_list_and_empty_list():
    out = shiminstall.ensure_init_files("terminal:\n  shell_init_files: ['~/.zshenv']\n", ENTRY)
    assert shiminstall.read_init_files(out) == ["~/.zshenv", ENTRY]
    out = shiminstall.ensure_init_files("terminal:\n  shell_init_files: []\n", ENTRY)
    assert shiminstall.read_init_files(out) == DEFAULTS + [ENTRY]


def test_init_files_respect_auto_source_off():
    out = shiminstall.ensure_init_files("terminal:\n  auto_source_bashrc: false\n", ENTRY)
    assert shiminstall.read_init_files(out) == [ENTRY]


def test_init_files_move_entry_to_the_end():
    text = f"terminal:\n  shell_init_files:\n  - {ENTRY}\n  - ~/.zshenv\n"
    out = shiminstall.ensure_init_files(text, ENTRY)
    assert shiminstall.read_init_files(out) == ["~/.zshenv", ENTRY]


def test_inline_terminal_is_left_alone():
    with pytest.raises(ValueError):
        shiminstall.ensure_init_files("terminal: {backend: local}\n", ENTRY)


def tool_dir(tmp_path, name, tool=None):
    d = tmp_path / name
    d.mkdir(parents=True)
    if tool:
        (d / tool).write_text("#!/bin/sh\n")
        (d / tool).chmod(0o755)
    return str(d)


PLIST = """<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
\t<key>EnvironmentVariables</key>
\t<dict>
\t\t<key>PATH</key>
\t\t<string>{path}</string>
\t</dict>
</dict>
</plist>
"""


def test_plist_path_goes_after_hermes_entries(tmp_path):
    home = tmp_path / "hermes"
    h1, h2 = tool_dir(home, "a"), tool_dir(home, "b")
    brew, usr = tool_dir(tmp_path, "brew", "gh"), tool_dir(tmp_path, "usr", "git")
    text = PLIST.format(path=":".join([h1, h2, brew, usr]))
    out = shiminstall.ensure_plist_path(text, "/S", str(home))
    assert shiminstall.plist_path_entries(out) == [h1, h2, "/S", brew, usr]
    assert shiminstall.ensure_plist_path(out, "/S", str(home)) == out
    assert out.replace(":/S", "") == text  # nothing else in the file moves


def test_plist_path_never_after_a_hermes_dir_with_git(tmp_path):
    home = tmp_path / "hermes"
    h1, hgit = tool_dir(home, "a"), tool_dir(home, "g", "git")
    out = shiminstall.ensure_plist_path(PLIST.format(path=f"{h1}:{hgit}:/usr/bin"), "/S", str(home))
    assert shiminstall.plist_path_entries(out)[:3] == [h1, "/S", hgit]


def test_install_then_status(hold, tmp_path):
    hh = config.hermes_home()
    (hh / "config.yaml").write_text(PROFILE_LIKE)
    (hh / "profiles" / "alpha").mkdir(parents=True)
    (hh / "profiles" / "alpha" / "config.yaml").write_text("terminal:\n  backend: local\n")
    plist = tmp_path / "gw.plist"
    plist.write_text(PLIST.format(path=f"{hh}/tools/node/bin:/opt/homebrew/bin:/usr/bin"))
    assert not all(ok for ok, _ in shiminstall.status(plist=plist))
    done = shiminstall.install(write=True, py=sys.executable, plist=plist)
    assert len(done) == 6  # two shims, the init file, two configs, the plist
    assert all(ok for ok, _ in shiminstall.status(plist=plist)), shiminstall.status(plist=plist)
    assert shiminstall.install(write=True, py=sys.executable, plist=plist) == []
    assert list(hh.glob("config.yaml.bak.caduceus-*")) and list(tmp_path.glob("gw.plist.bak.caduceus-*"))


def test_install_keeps_permissions_and_links(tmp_path):
    hh = config.hermes_home()
    cfg, plist = hh / "config.yaml", tmp_path / "gw.plist"
    real = tmp_path / "dotfiles.yaml"
    real.write_text(PROFILE_LIKE)
    (hh / "profiles" / "alpha").mkdir(parents=True)
    linked = hh / "profiles" / "alpha" / "config.yaml"
    linked.symlink_to(real)
    cfg.write_text(PROFILE_LIKE)
    plist.write_text(PLIST.format(path=f"{hh}/tools/node/bin:/opt/homebrew/bin:/usr/bin"))
    for f, mode in ((cfg, 0o600), (real, 0o600), (plist, 0o640)):
        f.chmod(mode)
    old = os.umask(0o022)
    try:
        shiminstall.install(write=True, py=sys.executable, plist=plist)
    finally:
        os.umask(old)
    assert cfg.read_text() != PROFILE_LIKE and real.read_text() != PROFILE_LIKE
    assert [f.stat().st_mode & 0o777 for f in (cfg, real, plist)] == [0o600, 0o600, 0o640]
    assert linked.is_symlink()


def test_write_is_never_readable_by_others_on_the_way(tmp_path, monkeypatch):
    target, seen = tmp_path / "config.yaml", []
    target.write_text("old")
    target.chmod(0o600)
    real = os.replace
    monkeypatch.setattr(os, "replace",
                        lambda a, b: (seen.append(os.stat(a).st_mode & 0o777), real(a, b)))
    (tmp_path / "config.yaml.tmp-caduceus").write_text("left by a crash")  # 0644
    shiminstall._write(target, "new")
    assert seen == [0o600] and target.read_text() == "new"
    assert [f.name for f in tmp_path.glob("config.yaml*")] == ["config.yaml"]


def test_install_without_write_changes_nothing(tmp_path):
    hh = config.hermes_home()
    (hh / "config.yaml").write_text(PROFILE_LIKE)
    assert shiminstall.install(write=False, py=sys.executable, plist=tmp_path / "none.plist")
    assert (hh / "config.yaml").read_text() == PROFILE_LIKE
    assert not shiminstall.shim_dir().exists()


def test_init_script_puts_shims_first(tmp_path):
    sdir = tmp_path / "shims"
    script = tmp_path / "init.sh"
    script.write_text(shiminstall.init_script(sdir))
    out = run("sh", "-c", f'PATH="/usr/bin:{sdir}:/bin"; . "{script}"; echo "$PATH"').stdout.strip()
    assert out == f"{sdir}:/usr/bin:/bin"


def test_status_notices_a_missing_source(hold, tmp_path):
    plist = tmp_path / "none.plist"
    gone = tmp_path / "gone"
    shiminstall.install(write=True, py=sys.executable, plist=plist)
    text = (shiminstall.shim_dir() / "gh").read_text()
    (shiminstall.shim_dir() / "gh").write_text(
        text.replace(f"src={shiminstall.source_root()}", f"src={gone}"))
    rows = dict((line.split()[0], ok) for ok, line in shiminstall.status(plist=plist))
    assert rows[str(shiminstall.shim_dir() / "git")] is True
    assert rows[str(shiminstall.shim_dir() / "gh")] is False
