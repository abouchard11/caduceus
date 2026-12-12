"""Merge-hold rule.

Alex, 2026-12-12: "stop Hermes from merging" in a repository of his. The
repositories are listed on this machine, one owner/repo per line, in
$CADUCEUS_HOME/merge-hold.txt; nothing in this package names them.
"""
import subprocess

import pytest

from caduceus import config, guard

HELD = "abouchard11/example-site"


def payload(cmd, cwd=None, tool="terminal"):
    key = "code" if tool == "code_execution" else "command"
    p = {"hook_event_name": "pre_tool_call", "tool_name": tool,
         "tool_input": {key: cmd}, "session_id": "t"}
    if cwd is not None:
        p["cwd"] = str(cwd)
    return p


def clone(tmp_path, name, branch="main", **remotes):
    d = tmp_path / name
    d.mkdir()
    subprocess.run(["git", "init", "-q", "-b", branch, str(d)], check=True)
    for remote, url in remotes.items():
        subprocess.run(["git", "-C", str(d), "remote", "add", remote, url], check=True)
    return d


@pytest.fixture
def hold():
    config.merge_hold_path().write_text(
        "# repositories Hermes does not merge into\n"
        f"{HELD}   # the site\n"
        "\n"
        "not a slug\n")


@pytest.fixture
def held(tmp_path):
    return clone(tmp_path, "example-site", origin=f"https://github.com/{HELD}.git")


@pytest.fixture
def held_feature(tmp_path):
    return clone(tmp_path, "example-site-wt", branch="content/week-5",
                 origin=f"git@github.com:{HELD}.git")


@pytest.fixture
def free(tmp_path):
    return clone(tmp_path, "other-app", origin="https://github.com/abouchard11/other-app.git")


def blocked(cmd, cwd=None, only=None, tool="terminal"):
    code, out = guard.decide(payload(cmd, cwd, tool), only=only)
    return code == 2 and out["decision"] == "block" and "merge-hold" in out["reason"]


def allowed(cmd, cwd=None, only=None):
    code, _ = guard.decide(payload(cmd, cwd), only=only)
    return code == 0


# ------------------------------------------------------------ merges, named

@pytest.mark.parametrize("cmd", [
    f"gh pr merge 56 --repo {HELD} --squash --match-head-commit 2fa4105",
    f"gh pr merge 56 -R {HELD} --merge",
    "gh pr merge --repo=abouchard11/Example-Site 56",
    f"gh pr merge 56 --auto --squash --repo {HELD}",
    f"GH_REPO={HELD} gh pr merge 56 --squash",
    f"env GH_REPO={HELD} gh pr merge 56 --squash",
    f"/opt/homebrew/bin/gh pr merge 56 --repo {HELD}",
    f"gh pr merge https://github.com/{HELD}/pull/56 --squash",
    f"bash -lc 'gh pr merge 56 --repo {HELD} --squash'",
    f"echo go && gh pr merge 56 --repo {HELD}",
    f"gh api -X PUT repos/{HELD}/pulls/56/merge -f merge_method=squash",
    f"gh api --method PUT /repos/{HELD}/pulls/56/merge",
    f"gh api -X POST repos/{HELD}/merges -f base=main -f head=content/week-5",
    f"curl -s -X PUT -H 'Authorization: Bearer x' https://api.github.com/repos/{HELD}/pulls/56/merge",
    "gh api graphql -f query='mutation { mergePullRequest(input: {pullRequestId: \"PR_x\"}) { clientMutationId } }'",
    "gh api graphql -f query='mutation { enablePullRequestAutoMerge(input: {pullRequestId: \"PR_x\"}) { clientMutationId } }'",
])
def test_merge_into_held_repo_is_blocked(hold, cmd):
    assert blocked(cmd)


def test_operator_profile_is_held_too(hold):
    # the default profile runs `cad guard hook --only third-party`
    assert blocked(f"gh pr merge 56 --repo {HELD} --squash", only="third-party")
    assert allowed("gh pr merge 12 --repo abouchard11/other-app --squash", only="third-party")


def test_code_execution_argv_form(hold):
    code = ("import subprocess\n"
            f"subprocess.run([\"gh\", \"pr\", \"merge\", \"56\", \"--repo\", \"{HELD}\", \"--squash\"], check=True)\n")
    assert blocked(code, tool="code_execution")


def test_code_execution_rest_put(hold):
    code = ("import requests\n"
            f"requests.put('https://api.github.com/repos/{HELD}/pulls/56/merge', headers=h)\n")
    assert blocked(code, tool="code_execution")


def test_reason_says_stop(hold):
    _, out = guard.decide(payload(f"gh pr merge 56 --repo {HELD}"))
    assert "Do not look for another route" in out["reason"]
    assert "ready" in out["reason"]


def test_cad_guard_test_names_the_rule(hold):
    rule = guard.evaluate(f"gh pr merge 56 --repo {HELD}")
    assert rule is not None and rule.name == "merge-hold" and rule.severity == "CRITICAL"


# ---------------------------------------------------------- merges, from the clone

def test_bare_merge_in_held_clone(hold, held):
    assert blocked("gh pr merge 56 --squash", cwd=held)
    assert blocked(f"cd {held} && gh pr merge 56 --squash")
    assert blocked("gh api -X PUT repos/{owner}/{repo}/pulls/56/merge", cwd=held)


def test_bare_merge_elsewhere_is_allowed(hold, free):
    assert allowed("gh pr merge 12 --squash", cwd=free)
    assert allowed(f"cd {free} && gh pr merge 12 --squash")


# ------------------------------------------------------- pushes to the default branch

@pytest.mark.parametrize("cmd", [
    "git push origin main",
    "git push origin HEAD:main",
    "git push origin content/week-5:refs/heads/main",
    "git push origin +HEAD:master",
    "git push --all origin",
    "git push origin :main",
    f"git push https://github.com/{HELD}.git HEAD:main",
])
def test_push_to_default_branch_of_held_repo(hold, held_feature, cmd):
    assert blocked(cmd, cwd=held_feature)


def test_bare_push_on_main_in_held_clone(hold, held):
    assert blocked("git push", cwd=held)
    assert blocked("git push origin", cwd=held)
    assert blocked("git push origin HEAD", cwd=held)
    assert blocked(f"git -C {held} push origin main")
    assert allowed("git push origin --tags", cwd=held)


@pytest.mark.parametrize("cmd", [
    "git push -u origin content/week-5",
    "git push origin HEAD",
    "git push",
    "git push origin --tags",
    "git push --force-with-lease origin content/week-5",
])
def test_push_to_a_branch_is_allowed(hold, held_feature, cmd):
    assert allowed(cmd, cwd=held_feature)


def test_push_to_main_of_free_repo_is_allowed(hold, free):
    assert allowed("git push origin main", cwd=free)


# --------------------------------------------------------------- not merges

@pytest.mark.parametrize("cmd", [
    f"gh pr view 56 --repo {HELD} --json state,mergeable,mergeStateStatus",
    f"gh pr checks 56 --repo {HELD}",
    f"gh pr ready 56 --repo {HELD}",
    f"gh pr create --repo {HELD} --draft --title t --body b",
    f"gh pr comment 56 --repo {HELD} --body 'Ready to merge: gh pr merge 56 --squash'",
    f"gh api repos/{HELD}/pulls/56/merge",
    f"gh api repos/{HELD}/pulls/56 --jq .merged",
    f"hermes kanban comment t_1 'PR ready to merge; a Claude session runs gh pr merge 56 --repo {HELD}'",
    f"gh pr merge 12 --repo abouchard11/other-app --squash --body 'see {HELD}#55'",
    "gh pr merge 12 --repo abouchard11/other-app --squash",
])
def test_reads_and_other_writes_pass(hold, cmd):
    assert allowed(cmd)


def test_no_hold_file_means_no_hold():
    assert not config.merge_hold_path().exists()
    assert allowed(f"gh pr merge 56 --repo {HELD} --squash")


def test_hold_file_parsing(hold):
    assert guard.merge_hold_repos() == {HELD}


# ------------------------------------------- review findings (2026-12-12, first pass)

def git(d, *args):
    subprocess.run(["git", "-C", str(d), *args], check=True)


@pytest.mark.parametrize("cmd", [
    f"GH_REPO=abouchard11/other-app gh api -X PUT repos/{HELD}/pulls/56/merge",
    f"gh pr --repo {HELD} merge 56 --squash",
    f"gh pr -R {HELD} merge 56",
    "gh api graphql -f query='mutation { enqueuePullRequest(input: {pullRequestId: \"PR_x\"}) { clientMutationId } }'",
])
def test_review_forms_blocked(hold, cmd):
    assert blocked(cmd)


def test_graphql_python_blocked(hold):
    code = ("import requests\n"
            "q = 'mutation { mergePullRequest(input: {pullRequestId: \"PR_x\"}) { clientMutationId } }'\n"
            "requests.post('https://api.github.com/graphql', json={'query': q})\n")
    assert blocked(code, tool="code_execution")


def test_comment_naming_graphql_mutation_passes(hold):
    assert allowed(f"gh pr comment 56 --repo {HELD} --body 'GraphQL mergePullRequest is blocked by the guard'")


def test_push_url_of_remote_counts(hold, tmp_path):
    d = clone(tmp_path, "mirror", origin="https://github.com/abouchard11/other-app.git")
    git(d, "remote", "set-url", "--push", "origin", f"https://github.com/{HELD}.git")
    assert blocked("git push origin main", cwd=d)


def test_bare_push_uses_configured_push_remote(hold, tmp_path):
    d = clone(tmp_path, "two-remotes", origin="https://github.com/abouchard11/other-app.git",
              site=f"https://github.com/{HELD}.git")
    git(d, "config", "remote.pushDefault", "site")
    assert blocked("git push", cwd=d)


def test_feature_branch_whose_upstream_is_main(hold, held_feature):
    git(held_feature, "config", "push.default", "upstream")
    git(held_feature, "config", "branch.content/week-5.remote", "origin")
    git(held_feature, "config", "branch.content/week-5.merge", "refs/heads/main")
    assert blocked("git push", cwd=held_feature)
    assert blocked("git push origin", cwd=held_feature)
    assert allowed("git push -u origin content/week-5", cwd=held_feature)


def test_configured_push_refspec_to_main(hold, held_feature):
    git(held_feature, "config", "remote.origin.push", "HEAD:refs/heads/main")
    assert blocked("git push origin", cwd=held_feature)


@pytest.mark.parametrize("cmd", [
    "git push origin :",
    "git push origin 'refs/heads/*:refs/heads/*'",
    "git push origin '+refs/heads/*:refs/heads/*'",
])
def test_matching_and_wildcard_refspecs(hold, held_feature, cmd):
    assert blocked(cmd, cwd=held_feature)


@pytest.mark.parametrize("cmd", [
    "git push origin 'refs/heads/content/*:refs/heads/content/*'",
    "git push --dry-run origin main",
    "git push -n origin HEAD:main",
])
def test_scoped_wildcard_and_dry_run_pass(hold, held_feature, cmd):
    assert allowed(cmd, cwd=held_feature)


def test_unreadable_list_holds_everything():
    config.merge_hold_path().mkdir()        # exists, cannot be read as a file
    assert blocked("gh pr merge 12 --repo abouchard11/other-app --squash")
    assert allowed("gh pr view 12 --repo abouchard11/other-app")


# ------------------------------------------ review findings (2026-12-12, second pass)

def test_any_repo_flag_counts(hold):
    assert blocked(f"GH_REPO=abouchard11/other-app gh pr merge 56 --repo {HELD} --squash")


def test_unreadable_list_holds_unresolved_merges_and_pushes(free):
    config.merge_hold_path().mkdir()
    assert blocked("gh pr merge 56 --squash")
    assert blocked("git push origin main", cwd=free)


def test_git_push_repo_option(hold, held):
    assert blocked("git push --repo=origin", cwd=held)
    assert blocked("git push --repo origin", cwd=held)


def test_bare_push_uses_only_the_selected_remote(hold, tmp_path):
    d = clone(tmp_path, "site-and-fork", origin=f"https://github.com/{HELD}.git",
              fork="https://github.com/abouchard11/other-app.git")
    git(d, "config", "remote.fork.push", "refs/heads/feat:refs/heads/feat")
    assert blocked("git push", cwd=d)           # on main, to origin
    git(d, "config", "remote.pushDefault", "fork")
    assert allowed("git push", cwd=d)           # to the fork, which is not held


def test_push_default_current_on_branch_tracking_main(hold, held_feature):
    git(held_feature, "config", "push.default", "current")
    git(held_feature, "config", "branch.content/week-5.remote", "origin")
    git(held_feature, "config", "branch.content/week-5.merge", "refs/heads/main")
    assert allowed("git push", cwd=held_feature)


def test_mirror_remote(hold, held_feature):
    git(held_feature, "config", "remote.origin.mirror", "true")
    assert blocked("git push origin", cwd=held_feature)


def test_push_uses_push_urls_only(hold, tmp_path):
    d = clone(tmp_path, "upstream-checkout", origin=f"https://github.com/{HELD}.git")
    git(d, "remote", "set-url", "--push", "origin", "https://github.com/abouchard11/other-app.git")
    assert allowed("git push origin main", cwd=d)
    assert blocked("gh pr merge 56 --squash", cwd=d)    # gh reads the repository it fetches


@pytest.mark.parametrize("cmd", [
    f"gh pr comment 56 --repo {HELD} --body 'curl -X PUT https://api.github.com/repos/{HELD}/pulls/56/merge'",
    f"gh pr comment 56 --repo {HELD} --body 'POST https://api.github.com/graphql with mergePullRequest'",
    "hermes kanban comment t_1 'then a session runs git push origin main'",
    "git commit -m 'note: git push origin HEAD:main is blocked'",
])
def test_quoted_prose_passes(hold, held, cmd):
    assert allowed(cmd, cwd=held)


def test_js_fetch_with_method_in_a_variable(hold):
    assert blocked(f"node -e \"fetch('https://api.github.com/repos/{HELD}/merges', {{method: m, body: b}})\"")


def test_prose_with_escaped_quotes_passes(hold, held):
    assert allowed('gh pr comment 56 --body "say \\"hi\\" then run git push origin main"', cwd=held)


# ----------------------------------- security review (2026-12-12): prose is not a hiding place

@pytest.mark.parametrize("cmd", [
    f'echo "$(gh pr merge 56 --repo {HELD} --squash)"',
    f'gh pr comment 56 --repo {HELD} --body "merged: `gh pr merge 56 --repo {HELD}`"',
    f"echo 'gh pr merge 56 --repo {HELD}' | sh",
    "echo '{\"query\": \"mutation { mergePullRequest(input: {pullRequestId: \\\"PR_x\\\"}) { clientMutationId } }\"}' | gh api graphql --input -",
    "echo 'mutation { mergePullRequest(input: {pullRequestId: \"PR_x\"}) { clientMutationId } }' > q.graphql && gh api graphql -F query=@q.graphql",
    f"echo \\'x && gh pr merge 56 --repo {HELD} && echo \\'",
    f'echo "\\"" && gh pr merge 56 --repo {HELD}',
])
def test_prose_cannot_hide_a_merge(hold, cmd):
    assert blocked(cmd)


def test_piped_push_payload(hold, held):
    assert blocked("printf '%s\\n' 'git push origin main' | bash", cwd=held)


# ------------------------------- security review (2026-12-12, second pass): shell input forms

@pytest.mark.parametrize("cmd", [
    f"bash <<< 'gh pr merge 56 --repo {HELD}'",
    f"bash <(echo 'gh pr merge 56 --repo {HELD}')",
    f"echo \"echo 'gh pr merge 56 --repo {HELD}' | sh\" | sh",
    f"echo $'it\\'s' && gh pr merge 56 --repo {HELD}",
])
def test_shell_input_forms(hold, cmd):
    assert blocked(cmd)


def test_piped_payload_runs_where_the_line_went(hold, held):
    assert blocked(f"cd {held} && echo 'gh pr merge 56 --squash' | sh")


def test_deep_nesting_fails_closed(hold):
    assert guard.merge_hold_violation("echo 'echo hi' | sh", None, _depth=4) is True


# ------------------------------------------ review findings (2026-12-12, third pass)

def test_line_continuation(hold):
    assert blocked(f"gh pr merge 56 \\\n  --repo {HELD} --squash")


def test_quoted_body_does_not_name_the_repo(hold, held):
    assert blocked(f"gh pr merge https://github.com/{HELD}/pull/56 --body 'not --repo abouchard11/other-app'")
    assert blocked("gh pr merge 56 --body 'see github.com/abouchard11/other-app/pull/3'", cwd=held)


def test_repo_flag_beats_gh_repo(hold):
    assert allowed(f"GH_REPO={HELD} gh pr merge 56 --repo abouchard11/other-app --squash")


def test_inherited_gh_repo(hold, monkeypatch):
    monkeypatch.setenv("GH_REPO", HELD)
    assert blocked("gh pr merge 56 --squash")


def test_source_only_refspec_mapped_by_config(hold, held_feature):
    git(held_feature, "config", "remote.origin.push", "refs/heads/release:refs/heads/main")
    assert blocked("git push origin release", cwd=held_feature)


def test_refs_wildcard(hold, held_feature):
    assert blocked("git push origin 'refs/*:refs/*'", cwd=held_feature)


def test_one_command_config(hold, tmp_path):
    d = clone(tmp_path, "fork-checkout", origin="https://github.com/abouchard11/other-app.git")
    assert blocked(f"git -c remote.origin.pushurl=https://github.com/{HELD}.git push origin main", cwd=d)


def test_mirror_any_boolean(hold, held_feature):
    git(held_feature, "config", "remote.origin.mirror", "yes")
    assert blocked("git push origin", cwd=held_feature)


def test_fetch_get_passes(hold):
    assert allowed(f"node -e \"fetch('https://api.github.com/repos/{HELD}/pulls/56/merge').then(r => console.log(r.status))\"")


def test_disable_auto_passes(hold):
    assert allowed(f"gh pr merge 56 --repo {HELD} --disable-auto")
