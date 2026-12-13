"""Merge-hold rule in the guard hook.

Alex, 2026-12-12: Hermes does not merge in a repository of his listed in
$CADUCEUS_HOME/merge-hold.txt. The gh and git shims do the main work
(test_shim.py); the hook stops what never reaches gh or git by name.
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


def clone(tmp_path, name, **remotes):
    d = tmp_path / name
    d.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(d)], check=True)
    for remote, url in remotes.items():
        subprocess.run(["git", "-C", str(d), "remote", "add", remote, url], check=True)
    return d


@pytest.fixture
def hold():
    config.merge_hold_path().write_text(f"# held\n{HELD}  # the site\n")


@pytest.fixture
def held(tmp_path):
    return clone(tmp_path, "example-site", origin=f"https://github.com/{HELD}.git")


@pytest.fixture
def free(tmp_path):
    return clone(tmp_path, "other-app", origin="https://github.com/abouchard11/other-app.git")


def blocked(cmd, cwd=None, only=None, tool="terminal"):
    code, out = guard.decide(payload(cmd, cwd, tool), only=only)
    if code == 2:
        assert "merge-hold" in out["reason"]
    return code == 2


def allowed(cmd, cwd=None, only=None, tool="terminal"):
    code, _ = guard.decide(payload(cmd, cwd, tool), only=only)
    return code == 0


def test_no_list_no_hold(held):
    assert allowed(f"curl -X PUT https://api.github.com/repos/{HELD}/pulls/56/merge")
    assert allowed("/usr/bin/git push origin main", cwd=held)


@pytest.mark.parametrize("cmd", [
    f"curl -X PUT -H 'Authorization: Bearer $T' https://api.github.com/repos/{HELD}/pulls/56/merge",
    f"curl --request PUT https://api.github.com/repos/{HELD}/pulls/56/merge -d '{{}}'",
    f"curl -X POST https://api.github.com/repos/{HELD}/merges -d '{{\"base\":\"main\"}}'",
    f"curl -X PATCH https://api.github.com/repos/{HELD}/git/refs/heads/main -d '{{\"sha\":\"x\"}}'",
    f"curl -X PUT https://api.github.com/repos/{HELD}/contents/README.md -d @body.json",
    f"curl -X PATCH https://api.github.com/repos/{HELD}/git/refs/heads/develop -d '{{\"sha\":\"x\"}}'",
    f"wget --method=PUT https://api.github.com/repos/{HELD.upper()}/pulls/56/merge",
])
def test_rest_write_to_held_repo(hold, cmd):
    assert blocked(cmd)


def test_rest_write_in_code(hold):
    code = ("import requests\n"
            f"requests.put('https://api.github.com/repos/{HELD}/pulls/56/merge', headers=h)\n")
    assert blocked(code, tool="code_execution")


@pytest.mark.parametrize("cmd", [
    f"curl https://api.github.com/repos/{HELD}/pulls/56",
    f"curl -s https://api.github.com/repos/{HELD}/contents/README.md",
    "curl -X PUT https://api.github.com/repos/abouchard11/other-app/pulls/3/merge",
    f"curl -X PUT https://api.github.com/repos/{HELD}/pulls/56/requested_reviewers",
])
def test_reads_and_other_repos_pass(hold, cmd):
    assert allowed(cmd)


def test_graphql_merge_sent_straight_to_the_api(hold):
    q = '{"query":"mutation { mergePullRequest(input:{pullRequestId:\\"PR_x\\"}) { clientMutationId } }"}'
    assert blocked(f"curl -X POST https://api.github.com/graphql -d '{q}'")


def test_graphql_query_without_a_mutation_passes(hold):
    q = '{"query":"query { viewer { login } }"}  # mergePullRequest is not called'
    assert allowed(f"curl -X POST https://api.github.com/graphql -d '{q}'")


@pytest.mark.parametrize("cmd", [
    "/usr/bin/git push origin main",
    "/opt/homebrew/bin/git push",
    "cd sub && /usr/bin/git push origin HEAD:main",
    "PATH=/usr/bin:/bin git push origin main",
    "export PATH=/usr/bin:$PATH; git push origin main",
    "env -i HOME=$HOME git push origin main",
    "env -u PATH git push",
    "GIT_EXEC_PATH=/x git push origin main",
    "xcrun git push origin main",
    "/opt/homebrew/bin/gh pr merge 56 --squash",
])
def test_stepping_around_the_shims_in_a_held_clone(hold, held, cmd):
    assert blocked(cmd, cwd=held)


def test_stepping_around_names_the_repository(hold, tmp_path):
    assert blocked(f"/opt/homebrew/bin/gh pr merge 56 --repo {HELD} --squash", cwd=tmp_path)


@pytest.mark.parametrize("cmd", [
    "/usr/bin/git log --oneline -5",
    "/usr/bin/git status",
    "PATH=$PATH:~/bin npm test",
    "git push origin main",          # the git shim judges this one
    f"gh pr merge 56 --repo {HELD}",  # and the gh shim this one
])
def test_plain_commands_in_a_held_clone_pass(hold, held, cmd):
    assert allowed(cmd, cwd=held)


def test_full_path_in_an_unheld_clone_passes(hold, free):
    assert allowed("/usr/bin/git push origin main", cwd=free)


def test_operator_profile_hook_applies_it(hold, held):
    assert blocked("/usr/bin/git push origin main", cwd=held, only="third-party")
    assert allowed("git push origin main", cwd=held, only="third-party")


def test_unreadable_list_holds_everything(free):
    config.merge_hold_path().mkdir()
    assert blocked("/usr/bin/git push origin main", cwd=free)


@pytest.mark.parametrize("flag", ["--repo github.com/someone/project", "-R https://github.com/someone/project",
                                  "--repo ghe.example.com/someone/project"])
def test_third_party_reads_host_qualified_repo(flag):
    code, out = guard.decide(payload(f"gh pr comment 5 {flag} --body hi"))
    assert code == 2 and "third-party" in out["reason"]
