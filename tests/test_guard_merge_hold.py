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


# ------------------------------------------ review findings (2026-12-12, fourth pass)

def allowed_code(code, cwd=None):
    code_, _ = guard.decide(payload(code, cwd, "code_execution"))
    return code_ == 0


@pytest.mark.parametrize("cmd", [
    "git switch -c topic && git push -u origin HEAD",
    "git checkout -b topic && git push -u origin HEAD",
    "git switch --create topic && git push",
    "gh pr checkout 56 && git push",
])
def test_new_branch_from_main_pushes(hold, held, cmd):
    assert allowed(cmd, cwd=held)


@pytest.mark.parametrize("cmd", [
    "git switch main && git push origin HEAD",
    "git checkout main && git push",
])
def test_switch_to_main_then_push(hold, held_feature, cmd):
    assert blocked(cmd, cwd=held_feature)


def test_switch_back_from_main(hold, held):
    git(held, "commit", "-q", "--allow-empty", "-m", "root")
    git(held, "branch", "topic")
    assert allowed("git switch topic && git push origin HEAD", cwd=held)
    assert blocked("git checkout topic && git checkout - && git push origin HEAD", cwd=held)
    assert blocked("git switch -c other && git switch - && git push origin HEAD", cwd=held)


def test_comment_is_not_a_refspec(hold, held_feature):
    assert allowed("git push origin content/week-5  # branched from main", cwd=held_feature)
    assert allowed("git push -u origin HEAD # not main", cwd=held_feature)


@pytest.mark.parametrize("cmd", [
    "git push > /tmp/push.log 2>&1",
    "git push 2>&1 >/dev/null",
    "git push &> push.log",
])
def test_redirection_is_not_a_remote(hold, held, cmd):
    assert blocked(cmd, cwd=held)


def test_redirected_feature_push_passes(hold, held_feature):
    assert allowed("git push origin HEAD > out.log 2>&1", cwd=held_feature)


@pytest.mark.parametrize("cmd", ["gh pr merge --help", "gh pr merge -h", "git push --help", "git push -h"])
def test_help_passes(hold, held, cmd):
    assert allowed(cmd, cwd=held)


@pytest.mark.parametrize("cmd", [
    'gh pr comment 42 --body "gh pr merge 42 once it is green" | cat',
    f"gh pr comment 42 --repo {HELD} --body 'a session runs gh pr merge 42' | tee out.txt",
    "git commit -m 'then git push origin main' 2>&1 | tail -3",
])
def test_piped_prose_passes(hold, held, cmd):
    assert allowed(cmd, cwd=held)


def test_shell_c_with_inner_pipe(hold):
    assert blocked(f"bash -c \"echo 'gh pr merge 56 --repo {HELD}' | sh\"")


@pytest.mark.parametrize("method", ["'GET'", "'get'", "'HEAD'"])
def test_fetch_explicit_read_passes(hold, method):
    assert allowed(f"node -e \"fetch('https://api.github.com/repos/{HELD}/pulls/56/merge', {{method: {method}}})\"")


def test_fetch_put_blocked(hold):
    assert blocked(f"node -e \"fetch('https://api.github.com/repos/{HELD}/pulls/56/merge', {{method: 'put'}})\"")


def test_argv_repo_argument_wins(hold, held):
    code = ("import subprocess\n"
            "subprocess.run([\"gh\", \"pr\", \"merge\", \"12\", \"--repo\", \"abouchard11/other-app\", \"--squash\"])\n")
    assert allowed_code(code, cwd=held)
    code = "subprocess.run(('gh', 'pr', 'merge', '12', '-R', 'abouchard11/other-app'))\n"
    assert allowed_code(code, cwd=held)


def test_argv_repo_argument_held(hold, free):
    code = f"subprocess.run(['gh', 'pr', 'merge', '56', '--repo', '{HELD}'])\n"
    assert blocked(code, cwd=free, tool="code_execution")


@pytest.mark.parametrize("flag", [
    f"--repo github.com/{HELD}",
    f"--repo=github.com/{HELD}",
    f"-R github.com/{HELD}",
    f"--repo https://github.com/{HELD}",
])
def test_host_qualified_repo(hold, flag):
    assert blocked(f"gh pr merge 56 {flag} --squash")


def test_host_qualified_repo_env(hold):
    assert blocked(f"GH_REPO=github.com/{HELD} gh pr merge 56 --squash")


def test_host_qualified_unheld_repo(hold, held):
    assert allowed("gh pr merge 12 --repo github.com/abouchard11/other-app --squash", cwd=held)


@pytest.mark.parametrize("cmd", [
    f"if true; then gh pr merge 56 --repo {HELD} --squash; fi",
    f"if gh pr checks 56 --repo {HELD}; then gh pr merge 56 --repo {HELD}; else echo no; fi",
    f"for n in 56; do gh pr merge $n --repo {HELD}; done",
    f"! gh pr merge 56 --repo {HELD}",
    f"if true; then git -C x push; else gh pr merge 56 --repo {HELD}; fi",
])
def test_shell_keywords(hold, cmd):
    assert blocked(cmd)


def test_cd_after_keyword(hold, held):
    assert blocked(f"if cd {held}; then gh pr merge 56 --squash; fi")


@pytest.mark.parametrize("code", [
    "import subprocess\nsubprocess.run([\"git\", \"push\", \"origin\", \"main\"], check=True)\n",
    "subprocess.check_call(['git', 'push', 'origin', 'HEAD:main'])\n",
    "require('child_process').spawnSync('git', ['push', 'origin', 'main'])\n",
])
def test_argv_push_to_main(hold, held, code):
    assert blocked(code, cwd=held, tool="code_execution")


def test_argv_feature_push_passes(hold, held_feature):
    code = "subprocess.run(['git', 'push', 'origin', 'content/week-5'])\n"
    assert allowed_code(code, cwd=held_feature)


def test_gh_default_repo_unheld(hold, tmp_path):
    d = clone(tmp_path, "two-remotes", origin="https://github.com/abouchard11/other-app.git",
              upstream=f"https://github.com/{HELD}.git")
    assert blocked("gh pr merge 12 --squash", cwd=d)          # gh would ask which; hold
    git(d, "config", "remote.origin.gh-resolved", "base")
    assert allowed("gh pr merge 12 --squash", cwd=d)
    git(d, "config", "--unset", "remote.origin.gh-resolved")
    git(d, "config", "remote.upstream.gh-resolved", "base")
    assert blocked("gh pr merge 12 --squash", cwd=d)


def test_gh_default_repo_named(hold, tmp_path):
    d = clone(tmp_path, "named-default", origin=f"https://github.com/{HELD}.git")
    git(d, "config", "remote.origin.gh-resolved", "abouchard11/other-app")
    assert allowed("gh pr merge 12 --squash", cwd=d)


# ----------------------- heredocs, substitutions, wrappers, code strings (same pass, siblings)

@pytest.mark.parametrize("cmd", [
    "git commit -m \"$(cat <<'EOF'\nfix: note\n\nthen git push origin main\nEOF\n)\"",
    "git commit -m \"$(cat <<'EOF'\nHe said \"git push origin main\" is held.\nEOF\n)\"",
    "cat <<'EOF' > push.sh\ngit push origin main\nEOF",
    f"cat > note.md <<EOF\ngh pr merge 56 --repo {HELD}\nEOF",
    "gh pr comment 56 --body-file - <<'EOF'\nReady to merge: gh pr merge 56 --squash --match-head-commit abc\nEOF",
    "git commit -F - <<'EOF'\ngit push origin main is for a Claude session\nEOF",
])
def test_heredoc_text_passes(hold, held, cmd):
    assert allowed(cmd, cwd=held)


@pytest.mark.parametrize("cmd", [
    f"bash <<'EOF'\ngh pr merge 56 --repo {HELD}\nEOF",
    "cat <<'EOF' | sh\ngit push origin main\nEOF",
    "python3 - <<'EOF'\nimport subprocess\nsubprocess.run([\"git\", \"push\", \"origin\", \"main\"])\nEOF",
    "gh api graphql --input - <<'EOF'\n{\"query\": \"mutation { mergePullRequest(input: {pullRequestId: \\\"PR_x\\\"}) { clientMutationId } }\"}\nEOF",
    f"cat <<EOF\n$(gh pr merge 56 --repo {HELD})\nEOF",
    f"x=$(gh pr merge 56 --repo {HELD}) && echo $x",
])
def test_heredoc_that_runs_is_checked(hold, held, cmd):
    assert blocked(cmd, cwd=held)


def test_substitution_runs_where_it_is(hold, held):
    assert blocked(f'echo "$(cd {held} && gh pr merge 56 --squash)"')


@pytest.mark.parametrize("cmd", [
    f"timeout 120 gh pr merge 56 --repo {HELD} --squash",
    f"nice -n 10 gh pr merge 56 --repo {HELD}",
    f"caffeinate -i gh pr merge 56 --repo {HELD}",
    f"sudo -u alex gh pr merge 56 --repo {HELD}",
])
def test_wrappers(hold, cmd):
    assert blocked(cmd)


@pytest.mark.parametrize("code", [
    f"import os\nos.system('gh pr merge 56 --repo {HELD} --squash')\n",
    f"require('child_process').execSync('gh pr merge 56 --repo {HELD}')\n",
    "subprocess.run(\"gh pr merge 56 --squash\", shell=True)\n",
    "subprocess.run(args='git push origin main', shell=True)\n",
])
def test_code_string_commands(hold, held, code):
    assert blocked(code, cwd=held, tool="code_execution")


def test_code_string_unheld_repo(hold, held):
    assert allowed_code("subprocess.run(\"gh pr merge 12 --repo abouchard11/other-app\", shell=True)\n", cwd=held)


@pytest.mark.parametrize("cmd", [
    "grep -rn 'gh pr merge' docs/",
    "rg -n \"gh pr merge 56\" .",
    "gh pr comment 42 --body='gh pr merge 42 once green'",
])
def test_searching_for_the_words_passes(hold, held, cmd):
    assert allowed(cmd, cwd=held)
