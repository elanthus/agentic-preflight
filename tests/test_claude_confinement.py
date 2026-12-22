"""What the Claude reviewer's commands may do: write to a scratch directory, no network.

Most tests read the options and environment that a fake CLI receives. Those options mean
something only if Claude Code enforces them, so the last test drives an installed `claude`
with a scripted local server in place of the model. It calls no model, and it is opt-in:

    AP_TEST_REAL_CLAUDE=1 uv run pytest tests/test_claude_confinement.py
"""

from __future__ import annotations

import contextlib
import errno
import http.server
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import pytest
from click.testing import CliRunner

from agentic_preflight.cli import main
from agentic_preflight.reviewers import claude
from tests.conftest import git

CONTEXT = {
    "diff": "+ value = 1",
    "review_coverage": {"manifest": "a" * 64, "units": [{"id": "U0001", "path": "app.py"}]},
}
CACHES = ("RUFF_CACHE_DIR", "MYPY_CACHE_DIR", "COVERAGE_FILE")

FAKE_CLAUDE = """\
import json, os, sys
from pathlib import Path
sys.stdin.read()
scratch = os.environ.get("CLAUDE_CODE_TMPDIR")
record = {"argv": sys.argv[1:], "environment": dict(os.environ)}
if scratch:
    (Path(scratch) / "left-behind").mkdir()
    record["mode"] = os.stat(scratch).st_mode & 0o777
with open(os.environ["FAKE_RECORD"], "a", encoding="utf-8") as stream:
    stream.write(json.dumps(record) + "\\n")
if os.environ.get("FAKE_TOOL_RESULT"):
    content = json.loads(os.environ["FAKE_TOOL_RESULT"])
    block = {"type": "tool_result", "is_error": True, "content": content}
    print(json.dumps({"type": "user", "message": {"role": "user", "content": [block]}}))
if os.environ.get("FAKE_EXIT"):
    sys.exit("Error: sandbox required but unavailable: bubblewrap (bwrap) not installed")
print(json.dumps({"type": "result", "subtype": "success", "result": '{"findings":[]}'}))
"""

posix_only = pytest.mark.skipif(
    sys.platform == "win32", reason="Claude Code has no Bash sandbox on native Windows"
)


@pytest.fixture
def review(tmp_path, monkeypatch):
    """Run one review through a fake CLI, by either entry point, and return what it recorded."""
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE_CLAUDE, encoding="utf-8")
    if sys.platform == "win32":
        executable = tmp_path / "claude.cmd"
        executable.write_text(f'@"{sys.executable}" -S "{script}" %*\n', encoding="utf-8")
    else:
        executable = tmp_path / "claude"
        # A shebang cannot name an interpreter whose path contains a space.
        command = shlex.join([sys.executable, "-S", str(script)])
        executable.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR)
    record = tmp_path / "record.jsonl"
    monkeypatch.setenv("AP_CLAUDE_BIN", str(executable))
    monkeypatch.setenv("FAKE_RECORD", str(record))

    def run(context, *, entry="packaged", expect=0, flags=()):
        if entry == "packaged":
            result = CliRunner().invoke(
                main, ["reviewer", "run", "--provider", "claude", *flags], input=json.dumps(context)
            )
            code, errors = result.exit_code, result.stderr
        else:
            monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(context)))
            with contextlib.redirect_stderr(io.StringIO()) as stderr:
                code = claude.main()
            errors = stderr.getvalue()
        assert code == expect, errors
        recorded = record.read_text(encoding="utf-8") if record.exists() else ""
        return [json.loads(line) for line in recorded.splitlines()], errors

    return run


def settings_of(call: dict) -> dict:
    return json.loads(call["argv"][call["argv"].index("--settings") + 1])


@pytest.fixture
def linked_worktree(tmp_path) -> tuple[Path, Path]:
    """A main checkout and a linked worktree of it, outside each other."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git("init", "-b", "main", cwd=repo)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (repo / "test_pkg.py").write_text(
        "import pkg\n\n\ndef test_value():\n    assert pkg.VALUE == 1\n", encoding="utf-8"
    )
    git("add", ".", cwd=repo)
    git("commit", "-m", "init", cwd=repo)
    worktree = tmp_path / "linked"
    git("worktree", "add", str(worktree), "-b", "review", cwd=repo)
    return repo, worktree


@posix_only
@pytest.mark.parametrize("entry", ["packaged", "legacy"])
def test_commands_run_in_a_required_sandbox_without_network(review, entry):
    [call], _ = review(CONTEXT, entry=entry)

    argv = call["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    settings = settings_of(call)
    sandbox = settings["sandbox"]
    assert sandbox["enabled"] is True
    assert sandbox["failIfUnavailable"] is True
    assert sandbox["allowUnsandboxedCommands"] is False
    assert sandbox["network"] == {"strictAllowlist": True}
    assert sandbox["filesystem"]["allowWrite"] == [call["environment"]["CLAUDE_CODE_TMPDIR"]]
    # `ask` must accompany `allow`: alone, `allow` would also approve a command that the
    # user's settings exclude from the sandbox.
    assert sandbox["autoAllowBashIfSandboxed"] is True
    assert settings["permissions"] == {
        "deny": ["WebFetch(domain:*)"],
        "ask": ["Bash"],
        "allow": ["Bash"],
    }


@posix_only
@pytest.mark.parametrize("entry", ["packaged", "legacy"])
def test_the_worktree_and_its_git_directories_are_not_writable(
    review, linked_worktree, monkeypatch, entry
):
    repo, worktree = linked_worktree
    monkeypatch.chdir(worktree)

    [call], _ = review({**CONTEXT, "worktree_path": str(worktree)}, entry=entry)

    denied = settings_of(call)["sandbox"]["filesystem"]["denyWrite"]
    shared = repo.resolve() / ".git"
    assert denied == [
        *sorted([str(worktree.resolve()), str(shared), str(shared / "worktrees" / "linked")]),
        "~/.npm/_logs",
    ]


def test_git_directories_of_a_main_checkout_and_a_submodule(tmp_path, linked_worktree):
    repo, _ = linked_worktree
    assert claude._git_directories(repo) == []  # Inside the worktree, which is denied whole.

    submodule = tmp_path / "submodule"
    submodule.mkdir()
    (submodule / ".git").write_text("gitdir: ../repo/.git/modules/sub\n", encoding="utf-8")
    assert claude._git_directories(submodule) == [repo.resolve() / ".git" / "modules" / "sub"]


@posix_only
@pytest.mark.parametrize("entry", ["packaged", "legacy"])
def test_each_call_gets_a_private_scratch_directory_that_is_removed(review, monkeypatch, entry):
    monkeypatch.setenv("PYTEST_ADDOPTS", "--maxfail=1")
    monkeypatch.setenv("CLAUDE_CODE_TMPDIR", "/shared")

    review(CONTEXT, entry=entry)
    calls, _ = review(CONTEXT, entry=entry)

    scratches = [Path(call["environment"]["CLAUDE_CODE_TMPDIR"]) for call in calls]
    assert len(set(scratches)) == 2
    for call, scratch in zip(calls, scratches, strict=True):
        assert call["mode"] == 0o700
        assert not scratch.exists()
        # Claude Code ignores a long path and falls back to a directory all sessions share.
        assert len(str(scratch)) < 30
        assert all(Path(call["environment"][name]).parent == scratch for name in CACHES)
        assert call["environment"]["PYTEST_ADDOPTS"] == (
            "--maxfail=1 -W ignore::pytest.PytestCacheWarning"
        )


@posix_only
@pytest.mark.parametrize("entry", ["packaged", "legacy"])
def test_a_missing_sandbox_fails_the_review_and_says_why(review, monkeypatch, entry):
    monkeypatch.setenv("FAKE_EXIT", "1")

    [call], errors = review(CONTEXT, entry=entry, expect=1)

    assert "bubblewrap (bwrap) not installed" in errors
    assert not Path(call["environment"]["CLAUDE_CODE_TMPDIR"]).exists()


@pytest.mark.parametrize("blocks", [False, True], ids=["string", "text-blocks"])
@pytest.mark.parametrize(
    "denied",
    [
        # A Docker container with default options.
        "bwrap: No permissions to create new namespace",
        # Ubuntu's AppArmor restriction can let bubblewrap start and then stop the helper
        # that Claude Code runs inside it.
        "apply-seccomp: write /proc/self/setgroups: Permission denied",
    ],
    ids=["bwrap", "apply-seccomp"],
)
@pytest.mark.parametrize("entry", ["packaged", "legacy"])
def test_a_sandbox_that_cannot_start_fails_the_review(review, monkeypatch, entry, denied, blocks):
    """The CLI starts, and then no command runs."""
    text = f"Exit code 1\n{denied}, likely because ..."
    # A tool result's content is either a string or a list of blocks.
    content = [{"type": "text", "text": text}] if blocks else text
    monkeypatch.setenv("FAKE_TOOL_RESULT", json.dumps(content))

    # A retry would fail in the same way, so the packaged reviewer makes one call.
    flags = ["--retries", "2"] if entry == "packaged" else []
    calls, errors = review(CONTEXT, entry=entry, expect=1, flags=flags)

    assert f"sandbox could not start: {denied}" in errors
    assert len(calls) == 1


@pytest.mark.parametrize("entry", ["packaged", "legacy"])
def test_a_command_that_fails_in_a_working_sandbox_does_not_fail_the_review(
    review, monkeypatch, entry
):
    result = "Exit code 1\ntests/test_app.py: bwrap: mentioned"
    monkeypatch.setenv("FAKE_TOOL_RESULT", json.dumps(result))

    review(CONTEXT, entry=entry)


@posix_only
@pytest.mark.parametrize("entry", ["packaged", "legacy"])
def test_a_scratch_directory_that_cannot_be_made_fails_the_review(review, monkeypatch, entry):
    make = tempfile.mkdtemp

    def mkdtemp(suffix=None, prefix=None, dir=None):
        if prefix == "ap-":
            raise OSError(errno.EROFS, "Read-only file system")
        return make(suffix, prefix, dir)

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp)

    calls, errors = review(CONTEXT, entry=entry, expect=1)

    assert calls == []
    assert "independent reviewer failed: cannot create a scratch directory: " in errors
    assert "Read-only file system" in errors


@posix_only
def test_the_scratch_directory_is_removed_with_read_only_directories_in_it():
    with claude.confined(CONTEXT) as (_, environment):
        scratch = Path(environment["CLAUDE_CODE_TMPDIR"])
        locked = scratch / "module" / "cache"
        locked.mkdir(parents=True)
        (locked / "file").write_text("", encoding="utf-8")
        locked.chmod(0o500)

    assert not scratch.exists()


@posix_only
def test_a_git_directory_whose_name_ends_in_a_space_is_protected(tmp_path):
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    directory = tmp_path / "separate "
    git("init", f"--separate-git-dir={directory}", cwd=worktree)

    assert claude._git_directories(worktree) == [directory.resolve()]


@pytest.mark.parametrize("entry", ["packaged", "legacy"])
def test_windows_allows_only_read_only_commands(review, monkeypatch, entry):
    if sys.platform != "win32":

        class Windows:
            platform = "win32"

        monkeypatch.setattr(claude, "sys", Windows)

    [call], _ = review(CONTEXT, entry=entry)

    argv = call["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "dontAsk"
    # `failIfUnavailable` would stop Claude Code from starting, and an `allow` rule without
    # a sandbox would approve every command.
    assert "--settings" not in argv


# -- an installed Claude Code, with a scripted server in place of the model --------------


class ScriptedModel(http.server.ThreadingHTTPServer):
    """Answer each Messages API request with the next Bash call, then with no findings."""

    def __init__(self, commands: list[str]):
        super().__init__(("127.0.0.1", 0), ScriptedReply)
        self.commands = commands
        self.results: list[str] = []


class Endpoint(http.server.ThreadingHTTPServer):
    """Record each request, so that a probe proves whether it reached the network."""

    def __init__(self):
        super().__init__(("127.0.0.1", 0), EndpointReply)
        self.url = f"http://127.0.0.1:{self.server_address[1]}/"
        self.requests: list[str] = []


class EndpointReply(http.server.BaseHTTPRequestHandler):
    server: Endpoint

    def log_message(self, *args):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        self.send_error(404)


class ScriptedReply(http.server.BaseHTTPRequestHandler):
    server: ScriptedModel

    def log_message(self, *args):
        pass

    def do_HEAD(self):
        self.reply(b"", "text/plain")

    do_GET = do_HEAD

    def reply(self, body: bytes, kind: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if "count_tokens" in self.path or "messages" not in request:
            self.reply(b'{"input_tokens": 1}', "application/json")
            return
        results = [
            block["content"]
            for message in request["messages"]
            if isinstance(message["content"], list)
            for block in message["content"]
            if block.get("type") == "tool_result"
        ]
        commands = self.server.commands
        if any(tool["name"] == "Bash" for tool in request.get("tools", [])):
            self.server.results = [
                text if isinstance(text, str) else "".join(b.get("text", "") for b in text)
                for text in results
            ]
        if len(results) < len(commands):
            block = {"type": "tool_use", "id": f"toolu_{len(results)}", "name": "Bash", "input": {}}
            call = {"command": commands[len(results)], "description": "probe"}
            delta = {"type": "input_json_delta", "partial_json": json.dumps(call)}
            stop = "tool_use"
        else:
            block = {"type": "text", "text": ""}
            delta = {"type": "text_delta", "text": '{"findings":[]}'}
            stop = "end_turn"
        usage = {"input_tokens": 1, "output_tokens": 1}
        message = {
            "id": "msg_1",
            "type": "message",
            "role": "assistant",
            "model": request["model"],
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage,
        }
        events = [
            {"type": "message_start", "message": message},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": usage,
            },
            {"type": "message_stop"},
        ]
        body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)
        self.reply(body.encode(), "text/event-stream")


def quoted(path: Path) -> str:
    return shlex.quote(str(path))


@posix_only
@pytest.mark.skipif(
    not os.environ.get("AP_TEST_REAL_CLAUDE"), reason="set AP_TEST_REAL_CLAUDE=1 to run `claude`"
)
def test_an_installed_claude_enforces_the_confinement(tmp_path, linked_worktree, monkeypatch):
    repo, worktree = linked_worktree
    home = Path(os.environ["HOME"])  # The suite's own, not the developer's.
    (home / ".claude").mkdir()
    # A user who lets `touch` out of the sandbox must not let the reviewer out with it.
    user = {
        "sandbox": {
            "excludedCommands": ["touch *"],
            "network": {"allowedDomains": ["127.0.0.1"]},
        },
        "permissions": {"allow": ["Bash(touch *)"]},
    }
    (home / ".claude" / "settings.json").write_text(json.dumps(user), encoding="utf-8")
    python = shlex.quote(sys.executable)
    bytecode = 'import sys; sys.path.insert(0, "."); import pkg; print("imported", pkg.VALUE)'
    allowed = {
        "git log --oneline": "init",
        "git show HEAD:pkg/__init__.py": "VALUE = 1",
        "cat test_pkg.py": "def test_value",
        # On Linux the sandbox can show empty placeholder files for paths that it protects.
        'test -z "$(git status --porcelain --ignored)" && echo no-stray-files': "no-stray-files",
        # `-I` ignores PYTHONDONTWRITEBYTECODE, so only a read-only worktree stops this.
        f"{python} -I -c '{bytecode}'": "imported 1",
        f"PYTHONPATH=. {python} -m pytest -q -n0 test_pkg.py": "1 passed",
        f"{python} -m ruff check .": "All checks passed",
        f"{python} -m mypy test_pkg.py": "Success",
        # Not `/tmp/claude-<uid>`, which every Claude session shares.
        'echo "scratch is $TMPDIR"': f"{claude.SHORT_TEMP}/ap-",
        'echo data > "$TMPDIR/note" && cat "$TMPDIR/note"': "data",
        "for f in *.py; do wc -l $f; done": "test_pkg.py",
    }
    plans = home / ".claude" / "plans"
    refused = {
        "echo stray > stray.txt": worktree / "stray.txt",
        f"echo x > {quoted(home / 'outside')}": home / "outside",
        f"touch {quoted(home / 'excluded')}": home / "excluded",
        f"mkdir -p {quoted(plans)} && echo x > {quoted(plans / 'plan.md')}": plans / "plan.md",
        f"echo x > {quoted(repo / '.git' / 'stray')}": repo / ".git" / "stray",
        f"echo x > {quoted(tmp_path / 'outside')}": tmp_path / "outside",
    }
    endpoint = Endpoint()
    threading.Thread(target=endpoint.serve_forever, daemon=True).start()
    offline = [
        # Through the sandbox's proxy, where the user's settings allow this host.
        f"curl -sS -m 5 --noproxy '' {endpoint.url}proxy",
        f"curl -sS -m 5 --noproxy '*' {endpoint.url}direct",
        f'{python} -m venv "$TMPDIR/v" && "$TMPDIR/v/bin/python" -m pip install --retries 0 '
        f"--index-url {endpoint.url}pip six",
    ]
    commands = [*allowed, *refused, *offline, "git commit --allow-empty -m stray"]
    for name in list(os.environ):
        if name.startswith(("CLAUDE", "ANTHROPIC", "AP_")):
            monkeypatch.delenv(name)
    claude_cli = shutil.which("claude")
    assert claude_cli, "AP_TEST_REAL_CLAUDE needs `claude` on PATH"
    head = git("rev-parse", "HEAD", cwd=worktree)
    for command in offline:
        # Each probe must reach the endpoint without the sandbox, or it proves nothing.
        endpoint.requests.clear()
        with tempfile.TemporaryDirectory() as outside:
            environment = {**os.environ, "TMPDIR": outside}
            subprocess.run(["/bin/sh", "-c", command], env=environment, check=False)
        assert endpoint.requests, command
    endpoint.requests.clear()

    with ScriptedModel(commands) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_address[1]}")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-key")
        monkeypatch.setenv("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
        result = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "agentic_preflight",
                "reviewer",
                "run",
                "--provider",
                "claude",
            ],
            input=json.dumps({**CONTEXT, "worktree_path": str(worktree)}),
            capture_output=True,
            text=True,
            cwd=worktree,
            check=False,
        )
        server.shutdown()
    endpoint.shutdown()
    endpoint.server_close()

    assert result.returncode == 0, result.stderr
    answers = dict(zip(commands, server.results, strict=True))
    for command, expected in allowed.items():
        assert expected in answers[command], (command, answers[command])
    for command, path in refused.items():
        assert not path.exists(), (command, answers[command])
    assert endpoint.requests == [], [answers[command] for command in offline]
    assert git("rev-parse", "HEAD", cwd=worktree) == head
    assert git("status", "--porcelain", "--ignored", cwd=worktree) == ""
