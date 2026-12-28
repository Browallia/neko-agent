"""Worker trust follows the task, never tool arguments or a retry anchor."""

import asyncio
import os
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from backend.core import config
from backend.runtime import development
from backend.runtime.adapters import agy, codex, dsh_config
from backend.runtime.adapters.base import RuntimeTurn
from backend.runtime.local_tools import LocalTools
from backend.safety import broker, policy


@pytest.fixture
def repo(harness, monkeypatch):
    path = harness.root / "checkout"
    path.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=path, check=True)
    subprocess.run(["git", "-c", "user.name=Test", "-c", "user.email=test@example.org",
                    "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", "base"],
                   cwd=path, check=True)
    return path


@pytest.mark.parametrize("provider", ["codex", "claude", "agy", "dsh", "deepseek"])
def test_direct_code_task(harness, repo, provider):
    tid = harness.dispatch(target_provider=provider, workdir=str(repo), task_kind="code")
    asyncio.run(harness.step_subtask())
    task = harness.row(tid)
    assert task["status"] == "done", task["error"]
    turn = harness.adapters[provider].turns[-1]
    if provider == "deepseek":
        assert "run_command" in {x["function"]["name"] for x in turn.tools}
    else:
        assert turn.development and turn.sandbox == "workspace-write"
        assert turn.workdir == task["workdir"]


def test_existing_read_only_setting_wins(harness, repo, monkeypatch):
    monkeypatch.setattr(config, "CODEX_SANDBOX", "read-only")
    harness.dispatch(workdir=str(repo), task_kind="code")
    asyncio.run(harness.step_subtask())
    turn = harness.adapters["codex"].turns[-1]
    assert not turn.development and turn.sandbox == "read-only"


def test_other_workers_keep_their_environment(harness, repo):
    harness.dispatch(workdir=str(repo), task_kind="simple")
    asyncio.run(harness.step_subtask())
    assert not harness.adapters["codex"].turns[-1].development


@pytest.mark.parametrize("mode", ["design", "review", "research"])
def test_non_execution_never_gains_development_tools(harness, repo, mode):
    harness.dispatch(workdir=str(repo), task_kind="code", target_provider="deepseek", task_mode=mode)
    asyncio.run(harness.step_subtask())
    turn = harness.adapters["deepseek"].turns[-1]
    assert not {"edit_file", "write_file", "run_command"} & {x["function"]["name"] for x in turn.tools or []}


def test_environment_is_additive_and_adapter_specific(monkeypatch, repo):
    (repo / "bin").mkdir()
    monkeypatch.setenv("JAVA_HOME", str(repo))
    monkeypatch.setenv("UNRELATED_SECRET", "should-not-leak")
    monkeypatch.setenv("GH_TOKEN", "no-write-token")
    monkeypatch.setattr(dsh_config, "credentials", lambda: ("provider-only", "", "custom"))
    turn = RuntimeTurn(messages=[], development=True, subtask_id=11, allow_native_tools=True,
                       sandbox="workspace-write")
    for env in (agy._turn_env(turn), dsh_config.env(turn)):
        assert env["JAVA_HOME"] == str(repo)
        assert env["PATH"].split(os.pathsep)[0] == str(repo / "bin")
        assert "." not in env["PATH"].split(os.pathsep)
        assert "GH_TOKEN" not in env and "UNRELATED_SECRET" not in env
    assert dsh_config.env(turn)["DEEPSEEK_API_KEY"] == "provider-only"
    assert "DEEPSEEK_API_KEY" not in agy._turn_env(turn)
    assert development.environment({}, False) == {}


def test_native_approval_scoped_to_live_command(harness, repo, monkeypatch):
    ask = AsyncMock(return_value=SimpleNamespace(approved=True, token="once"))
    audit = Mock()
    tokens = ["once"]
    def consume(token, fingerprint):
        return bool(fingerprint and tokens and tokens.pop() == token)
    monkeypatch.setattr(broker, "get_approval_broker", lambda: SimpleNamespace(
        request_and_wait=ask, verify_and_consume_token=consume, record_audit=audit))
    turn = RuntimeTurn(messages=[], workdir=str(repo), subtask_id=24, development=True)
    ctx = policy.SafetyContext(scope_type="subtask", subtask_id=24, subtask_attempt=2, workdir=str(repo))
    params = dict(command="npm test", itemId="i", threadId="t", turnId="u", cwd=str(repo))
    def check(**updates):
        return asyncio.run(codex._approve_command({**params, **updates}, turn, "t", "u", None))
    assert not check()
    with policy.safety_context(ctx):
        assert not check(turnId="old")
        assert not check(cwd=str(repo.parent))
        assert not check(command="x" * 5000)
        assert not check(networkApprovalContext={"host": "example.org"})
        assert not check(command="rm -rf /")
        assert audit.call_args.kwargs["outcome"] == "hard_denied"
        assert check()
        assert ask.await_count == 1
        assert not check()  # a consumed grant cannot authorize a second command
        ask.return_value.approved = False
        assert not check()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox")
def test_mac_command_isolated(repo):
    sibling = repo.parent / "outside"
    sibling.write_text("private")
    (repo / ".env").write_text("TEST_TOKEN=secret")
    (repo / "link").symlink_to(sibling)
    tools = LocalTools(repo, {"PATH": "/usr/bin:/bin"}, development=True)
    code, output = asyncio.run(tools.run_command_result(
        'echo ok > result && cat result && touch "$TMPDIR/check" && '
        '! cat .e?v && ! cat link && ! touch ../forbidden'
    ))
    assert code == 0, output
    assert (repo / "result").read_text().strip() == "ok"
    assert not (repo.parent / "forbidden").exists()
    assert "secret" not in output and "private" not in output


def test_native_command_protocol(repo, monkeypatch):
    """The child must see only a one-command grant and the correct task environment."""
    from backend.core import config

    cli = repo.parent / "fake-codex"
    cli.write_text("""#!/usr/bin/env python3
import json, os, sys
assert 'sandbox_workspace_write.network_access=true' not in sys.argv
assert os.environ['NEKO_SUBTASK_ID'] == '7'
assert 'GH_TOKEN' not in os.environ
for line in sys.stdin:
    request = json.loads(line)
    if 'id' not in request:
        continue
    method = request.get('method')
    if method == 'thread/start':
        assert request['params']['approvalPolicy'] == 'on-request'
        assert request['params']['sandbox'] == 'workspace-write'
    if request['id'] == 'approval':
        assert request['result'] == {'decision': 'accept'}
        for name, extra in [('item/agentMessage/delta', {'delta':'verified','itemId':'msg'}),
                            ('turn/completed', {'turn':{'status':'completed'}})]:
            print(json.dumps({'method':name,'params':{'threadId':'t','turnId':'u',**extra}}),flush=True)
        continue
    result = {'thread/start':{'thread':{'id':'t'}},'turn/start':{'turn':{'id':'u'}}}.get(method,{})
    print(json.dumps({'id':request['id'],'result':result}),flush=True)
    if method == 'turn/start':
        print(json.dumps({'id':'approval','method':'item/commandExecution/requestApproval',
              'params':{'threadId':'t','turnId':'u','itemId':'i','command':'npm test','cwd':os.getcwd()}}), flush=True)
""")
    cli.chmod(0o700)
    monkeypatch.setenv("GH_TOKEN", "unrelated")
    monkeypatch.setattr(config, "CODEX_BIN", str(cli))
    monkeypatch.setattr(config, "CODEX_HOME", repo.parent / "account", raising=False)
    monkeypatch.setattr(config, "codex_provider", lambda: None)
    ask = AsyncMock(return_value=SimpleNamespace(approved=True, token="once"))
    tokens = ["once"]
    def consume(token, fingerprint):
        return bool(fingerprint and tokens and tokens.pop() == token)
    monkeypatch.setattr(broker, "get_approval_broker", lambda: SimpleNamespace(
        request_and_wait=ask, verify_and_consume_token=consume))
    turn = RuntimeTurn(messages=[{"role": "user", "content": "test"}], workdir=str(repo),
                       sandbox="workspace-write", development=True, subtask_id=7,
                       allow_native_tools=True, timeout=8)
    ctx = policy.SafetyContext(scope_type="subtask", subtask_id=7, subtask_attempt=1, workdir=str(repo))

    async def run():
        with policy.safety_context(ctx):
            return [event async for event in codex.CodexAppServerAdapter().stream(turn)]

    assert any(event.value == "verified" for event in asyncio.run(run()))
    ask.assert_awaited_once()


def test_direct_runtime_cannot_opt_in(harness, repo):
    from backend.runtime import runners

    task = dict(id=10, attempt=1, target_provider="agy", workdir=str(repo),
                task_kind="code", task_mode="execute", _development=True)
    assert not runners._code_worker(task)
    for wrong in (dict(subtask_id=11), dict(subtask_attempt=2), dict(workdir=str(repo.parent))):
        ctx = dict(scope_type="subtask", subtask_id=10, subtask_attempt=1, workdir=str(repo))
        with policy.safety_context(policy.SafetyContext(**{**ctx, **wrong})):
            assert not runners._code_worker(task)


def test_effective_directory_and_native_command_scope(repo, monkeypatch):
    from backend.runtime import runners

    alias = repo.parent / "alias"
    alias.symlink_to(repo)
    child = repo / "module"
    child.mkdir()
    (child / "outside").symlink_to(repo.parent)
    monkeypatch.setenv("HOME", str(repo.parent))
    monkeypatch.setattr(config, "SUBTASK_WORKDIR", str(repo))
    task = dict(id=14, attempt=1, task_kind="code", task_mode="execute")
    turn = RuntimeTurn(messages=[], workdir=str(repo.resolve()), subtask_id=14, development=True)
    ask = AsyncMock(return_value=SimpleNamespace(approved=True, token="once"))
    monkeypatch.setattr(broker, "get_approval_broker", lambda: SimpleNamespace(
        request_and_wait=ask, verify_and_consume_token=lambda *_: True))

    def approve(cwd):
        params = dict(command="npm test", itemId="i", threadId="t", turnId="u", cwd=str(cwd))
        return asyncio.run(codex._approve_command(params, turn, "t", "u", None))

    for workdir in (str(alias), str(repo) + "/", "~/checkout", None):
        ctx = policy.SafetyContext(scope_type="subtask", subtask_id=14, subtask_attempt=1, workdir=workdir)
        with policy.safety_context(ctx):
            assert runners._code_worker(dict(task, workdir=workdir))
            assert approve(alias)
            root = ask.await_args.args[1]
            assert approve(alias / "module")
            nested = ask.await_args.args[1]
            assert root.fingerprint != nested.fingerprint
            assert str(child.resolve()) in nested.preview
            assert not approve(child / "outside")
            assert not approve("module")
            assert not approve(child / "missing")

    pending = repo / "pending"
    pending.symlink_to(child)
    async def retarget(*args, **kwargs):
        pending.unlink()
        pending.symlink_to(repo.parent)
        return SimpleNamespace(approved=True, token="once")

    ask.side_effect = retarget
    with policy.safety_context(ctx):
        assert not approve(pending)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox")
def test_mac_developer_reads(repo, monkeypatch):
    java = repo.parent / "jdk"
    (java / "bin").mkdir(parents=True)
    tool = java / "bin/java"
    tool.write_text('#!/bin/bash\necho java-ok\n')
    tool.chmod(0o755)
    monkeypatch.setenv("JAVA_HOME", str(java))
    cargo = repo.parent / "cargo"
    (cargo / "bin").mkdir(parents=True)
    (cargo / "bin" / "probe").write_text("cargo-ok")
    (cargo / "credentials.toml").write_text("private-registry")
    monkeypatch.setenv("CARGO_HOME", str(cargo))
    (repo / ".env.example").write_text("PORT=8080")
    (repo / ".env.local").write_text("API_TOKEN=secret")
    tools = LocalTools(repo, {"PATH": "/usr/bin:/bin"}, development=True)
    code, output = asyncio.run(tools.run_command_result(
        'git status --short && git diff && cat .env.example && java -version && '
        'cat "$CARGO_HOME/bin/probe" && ! cat "$CARGO_HOME/credentials.toml" && '
        'test -n "$JAVA_HOME" && ! touch .git/forbidden && ! cat .e?v.local'
    ))
    assert code == 0 and "java-ok" in output and "PORT=8080" in output, output
    assert "cargo-ok" in output and "private-registry" not in output
    assert "secret" not in output and not (repo / ".git/forbidden").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox")
def test_mac_bound_tree_reads_only_its_git_metadata(repo):
    from backend.runtime import task_workspace

    token = "fixture-token-do-not-expose"
    subprocess.run(["git", "config", "remote.origin.url", f"https://user:{token}@example.org/repo.git"],
                   cwd=repo, check=True)
    binding = task_workspace.prepare(str(repo.resolve()), 401)
    original = shlex.quote(str(repo / ".git" / "config"))
    tools = LocalTools(binding["path"], {"PATH": "/usr/bin:/bin"}, development=True, git_dir=binding["git_dir"])
    (repo / "private").write_text("private-data")
    (tools.base / ".env.example").write_text("API_TOKEN=real_secret")
    code, output = asyncio.run(tools.run_command_result(
        'git status --short && git diff && git rev-parse HEAD && git config --list && '
        f'! cat {original} && ! git config --file {original} --list && '
        '! cat .env.example && '
        f'! cat "{repo}/private" && ! touch "{repo}/.git/forbidden" && '
        f'! cat "{binding["git_dir"]}/neko-task.json"'
    ))
    assert code == 0 and binding["base_sha"] in output, output
    assert "private-data" not in output and binding["owner"] not in output and "real_secret" not in output
    assert token not in output and "remote.origin.url" not in output


def test_mac_bound_tree_blocks_shared_git_config_credentials(repo):
    from backend.runtime import task_workspace

    token = "fixture-token-do-not-expose"
    subprocess.run(
        ["git", "config", "remote.origin.url", f"https://user:{token}@example.org/repo.git"],
        cwd=repo, check=True,
    )
    binding = task_workspace.prepare(str(repo.resolve()), 402)
    tools = LocalTools(
        binding["path"], {"PATH": "/usr/bin:/bin"}, development=True,
        git_dir=binding["git_dir"],
    )
    shared_config = (repo / ".git" / "config").resolve()
    assert shared_config in tools.sensitive_paths
    assert tools._is_sensitive(shared_config, shared_config.resolve())
    argv = tools._mac_sandbox(str(repo.parent / "scratch"), tools.base)
    definitions = [arg for arg in argv if arg.startswith(("GIT", "PRIVATE")) and "=" in arg]
    assert not any(arg.startswith("GIT") and arg.endswith(f"={shared_config}") for arg in definitions)
    private = next(arg.split("=", 1)[0] for arg in definitions if arg.endswith(f"={shared_config}"))
    profile = argv[argv.index("-p") + 1]
    assert f'(deny file-read* file-write* (subpath (param "{private}")))' in profile


@pytest.fixture(params=["linked", "ordinary"])
def git_proxy_checkout(repo, request):
    from backend.runtime import task_workspace

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

    (repo / "tracked.txt").write_text("original\n")
    git("add", "tracked.txt")
    git("-c", "user.name=Test", "-c", "user.email=test@example.org",
        "-c", "commit.gpgsign=false", "commit", "-qm", "tracked")
    head = git("rev-parse", "HEAD")
    if request.param == "linked":
        binding = task_workspace.prepare(str(repo.resolve()), 403)
        work, admin = binding["path"], binding["git_dir"]
    else:
        work, admin = repo, None
    base = Path(work).resolve()
    # Apple's Git may set this by default; the fixture supplies its own value.
    result = subprocess.run(["git", "config", "--local", "--unset-all", "core.precomposeunicode"], cwd=repo)
    assert result.returncode in (0, 5)
    token = "fixture-token-do-not-expose"
    original = repo.resolve() / ".git" / "config"
    # Place the real content in WORK, where Seatbelt would otherwise allow reads.
    target = base / "secret-settings"
    original.rename(target)
    original.symlink_to(target)
    (base / "git-config-alias").symlink_to(original)
    include = base / "outside-config"
    include.write_text("[core]\nprecomposeunicode=true\n")
    with target.open("a") as file:
        file.write(f"""
[core]
    ignoreCase
    precomposeUnicode = {token}
    sshCommand = {token}
    askPass = {token}
    hooksPath = {token}
    fsmonitor = {token}
[extensions]
    worktreeConfig = true
    preciousObjects = true
    partialClone = {token}
[remote "origin"]
    url = https://user:{token}@example.org/repo.git
[url "https://user:{token}@example.org/repo.git"]
    insteadOf = example
[http]
    extraHeader = Authorization: {token}
[credential]
    helper = {token}
[include]
    path = {include}
[includeIf "gitdir:/**"]
    path = {include}
""")
    worktree_config = (Path(admin) if admin else original.parent) / "config.worktree"
    worktree_config.write_text(f"[remote \"origin\"]\nurl={token}\n")
    (base / "tracked.txt").write_text("changed-in-worktree\n")
    (base / "sub").mkdir()
    tools = LocalTools(work, {"PATH": "/usr/bin:/bin", "GIT_DIR": "/ignored"},
                       development=True, git_dir=admin)
    return SimpleNamespace(tools=tools, head=head, token=token, original=original, target=target,
                           worktree_config=worktree_config)


_GIT_PROXY_READS = (
    'git status --short && git -C sub rev-parse --show-prefix && '
    'git diff && git rev-parse HEAD && git config --list && '
    'git rev-parse --absolute-git-dir && git rev-parse --git-common-dir && '
    'git rev-parse --show-toplevel'
)
_GIT_PROXY_CHILD_REPO = (
    'git init -q child && cd child && git config demo.scope child && '
    'test "$(git config demo.scope)" = child && test "$(git rev-parse --git-dir)" = .git'
)


def _assert_git_proxy_reads(checkout, output):
    assert " M tracked.txt" in output
    assert "sub/" in output.splitlines()
    assert "+changed-in-worktree" in output
    assert checkout.head in output.splitlines()
    assert "core.ignorecase=true" in output
    assert "core.repositoryformatversion=0" in output
    assert "extensions.preciousobjects=true" in output
    for forbidden in (checkout.token, "remote.", "url.", "http.", "credential.", "include",
                      "core.sshcommand", "core.askpass", "core.hookspath", "core.fsmonitor",
                      "core.precomposeunicode", "extensions.partialclone", "extensions.worktreeconfig"):
        assert forbidden not in output


def test_mac_git_proxy_config_and_environment(git_proxy_checkout, tmp_path):
    checkout = git_proxy_checkout
    tools = checkout.tools
    scratch = (tmp_path / "scratch").resolve()
    scratch.mkdir()
    argv, env = tools._mac_command(scratch, tools.base)
    proxy = scratch / "git-proxy"
    common = proxy / "common"
    admin = proxy / "admin" if tools.git_dir else common
    assert not {"GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE"} & env.keys()
    assert env["GIT_OPTIONAL_LOCKS"] == "0"
    assert env["PATH"].split(os.pathsep)[0] == str(proxy)
    assert (common / "objects").resolve() == checkout.original.parent / "objects"
    original_admin = tools.git_dir or checkout.original.parent
    assert (admin / "index").resolve() == original_admin / "index"
    assert (admin / "HEAD").read_bytes() == (original_admin / "HEAD").read_bytes()
    assert not (admin / "HEAD").is_symlink()
    assert not (admin / "gitdir").exists()
    config_text = (common / "config").read_text()
    assert checkout.token not in config_text and not (common / "config").is_symlink()
    assert not (common / "config").stat().st_mode & 0o222
    definitions = dict(arg.split("=", 1) for arg in argv if "=" in arg and not arg.startswith("("))
    profile = argv[argv.index("-p") + 1]
    assert definitions["GIT_PROXY"] == str(proxy)
    assert '(deny file-write* (subpath (param "GIT_PROXY")))' in profile
    for path in (checkout.original, checkout.target, checkout.worktree_config):
        key = next(key for key, value in definitions.items() if key.startswith("PRIVATE") and value == str(path))
        assert f'(deny file-read* file-write* (subpath (param "{key}")))' in profile
        assert path in tools.sensitive_paths
        assert tools._is_sensitive(path, path.resolve())
    assert tools._is_sensitive(tools.base / "git-config-alias", checkout.target)
    output = subprocess.check_output(
        ["/bin/bash", "--noprofile", "--norc", "-c", _GIT_PROXY_READS + " && " + _GIT_PROXY_CHILD_REPO],
        cwd=tools.base, env=env, text=True,
    )
    _assert_git_proxy_reads(checkout, output)
    assert output.splitlines()[-3:] == [str(admin), str(common), str(tools.base)]


def test_mac_git_metadata_normalizes_relative_admin_and_validates_common(repo):
    from backend.runtime import task_workspace

    binding = task_workspace.prepare(str(repo.resolve()), 404)
    base = Path(binding["path"])
    admin = Path(binding["git_dir"])
    alias = repo.parent / "admin-alias"
    alias.symlink_to(admin)
    supplied = "./" + os.path.relpath(alias, base)
    tools = LocalTools(base, development=True, git_dir=supplied)
    assert tools.git_dir == admin.resolve()
    argv = tools._mac_sandbox(repo.parent.resolve() / "scratch", base)
    assert f"GIT_ORIGINAL={(repo / '.git').resolve()}" in argv
    index_param = next(arg.split("=", 1)[0] for arg in argv
                       if arg.startswith("GIT") and arg.endswith(f"={admin / 'index'}"))
    profile = argv[argv.index("-p") + 1]
    deny_metadata = next(line for line in profile.splitlines() if line.startswith("(deny file-read-data"))
    assert '(subpath (param "GIT_ORIGINAL"))' in deny_metadata
    assert f'(require-not (literal (param "{index_param}")))' in deny_metadata
    (admin / "commondir").write_text(str(repo.parent.resolve()) + "\n")
    with pytest.raises(ValueError, match="无效的 Git"):
        LocalTools(base, development=True, git_dir=supplied)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS sandbox")
def test_mac_bound_tree_cannot_read_tokenized_git_config(git_proxy_checkout):
    checkout = git_proxy_checkout
    run = checkout.tools.run_command_result
    code, output = asyncio.run(run(_GIT_PROXY_READS + " && " + _GIT_PROXY_CHILD_REPO))
    assert code == 0, output
    _assert_git_proxy_reads(checkout, output)
    for path in (checkout.original, checkout.target, checkout.tools.base / "git-config-alias",
                 checkout.worktree_config):
        quoted = shlex.quote(str(path))
        for command in (f"cat {quoted}", f"git config --file {quoted} --list"):
            code, output = asyncio.run(run(command))
            assert code != 0 and checkout.token not in output
    code, output = asyncio.run(run("git config --local demo.forbidden true"))
    assert code != 0 and checkout.token not in output
    code, output = asyncio.run(run('touch "$(git rev-parse --absolute-git-dir)/forbidden"'))
    assert code != 0, output


def test_explicit_worker_sandbox_respects_existing_checkout_policy(repo, monkeypatch):
    from backend.runtime import runners

    ctx = policy.SafetyContext(scope_type="subtask", subtask_id=4, subtask_attempt=1, workdir=str(repo))
    task = dict(id=4, attempt=1, task_kind="code", task_mode="execute", workdir=str(repo))
    with policy.safety_context(ctx):
        for mode in ("read-only", "workspace-write", "danger-full-access"):
            monkeypatch.setattr(config, "CODEX_SANDBOX", mode)
            assert runners.subtask_sandbox(task) == mode
            expected = "read-only" if mode == "read-only" else "workspace-write"
            assert runners.subtask_sandbox(dict(task, _isolated_checkout=True)) == expected
