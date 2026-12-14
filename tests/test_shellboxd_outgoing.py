"""shellboxd's POST /outgoing on a real git repo, outside the box: the folder a push runs in,
and what it would carry (branch and tag names, every commit no remote has). Its user is
whoever runs the tests here."""
from __future__ import annotations

import shutil
import subprocess

import pytest

from test_shellbox_net_tag import load_daemon

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.fixture
def d(tmp_path, monkeypatch):
    d = load_daemon()
    monkeypatch.setattr(d, "HOME", tmp_path)
    monkeypatch.setattr(d, "AS_AGENT", {})
    monkeypatch.setattr(d, "ENV", {"PATH": "/usr/bin:/bin:/usr/local/bin",
                                   "HOME": str(tmp_path), "LANG": "C.UTF-8"})
    monkeypatch.setattr(d, "exists", lambda name: False)
    return d


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=Box Test",
                    "-c", "user.email=box@users.noreply.example", *args],
                   check=True, capture_output=True)


def test_the_folder_a_push_runs_in(d, tmp_path):
    home = str(tmp_path)
    assert d.push_folder("git push", "/w") == "/w"
    assert d.push_folder("cd repo && git push origin main", "/w") == "/w/repo"
    assert d.push_folder("cd ~/a; cd b && git -C c push", "/w") == f"{home}/a/b/c"
    assert d.push_folder("git -c x=y -C $HOME/r push", "/w") == f"{home}/r"
    assert d.push_folder("cd /abs && gh repo create me/x --source . --push", "/w") == "/abs"


def test_what_a_push_would_carry_and_what_a_remote_has(d, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "notes.md").write_text("a line about the draft\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "first draft of the eval notes")
    _git(repo, "tag", "-a", "v0", "-m", "the first one")
    got = d.outgoing_call({"command": "cd repo && git push", "terminal": "work"})
    assert got["repo"] == str(repo) and got["truncated"] is False
    for piece in ("main", "v0 the first one", "first draft of the eval notes",
                  "+a line about the draft", "Author: Box Test <box@users.noreply.example>"):
        assert piece in got["text"], piece
    # what a remote has goes out no more: its commits are left out, the names stay
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "origin", "main")
    (repo / "notes.md").write_text("a second line\n")
    _git(repo, "commit", "-q", "-am", "second")
    got = d.outgoing_call({"command": "cd repo && git push"})
    assert "+a second line" in got["text"] and "first draft of the eval notes" not in got["text"]


def test_more_than_it_shows_is_truncated_and_no_repo_is_said(d, tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "big.txt").write_text("x" * 5000 + "\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "big")
    monkeypatch.setattr(d, "OUTGOING_MAX", 1000)
    got = d.outgoing_call({"command": "cd repo && git push"})
    assert got["truncated"] is True and len(got["text"].encode()) <= 1001
    (tmp_path / "plain").mkdir()
    with pytest.raises(d.Problem, match="git rev-parse"):
        d.outgoing_call({"command": "cd plain && git push"})
    with pytest.raises(d.Problem, match="is not a folder"):
        d.outgoing_call({"command": "cd nowhere && git push"})


# ---- the push's credential: granted to one terminal, served to what runs under it -------

TOKEN = {"forge.example": {"username": "someone", "password": "tok-" + "x" * 20}}


def test_a_grant_is_checked_kept_by_terminal_and_revoked(d, monkeypatch):
    import os
    d.grants.clear()
    for bad in ({"terminal": "work", "hosts": {}, "seconds": 60},
                {"terminal": "work", "hosts": {"forge.example": {"username": "u"}}, "seconds": 60},
                {"terminal": "work", "hosts": TOKEN, "seconds": 0},
                {"terminal": "Bad Name", "hosts": TOKEN, "seconds": 60}):
        with pytest.raises(d.Problem):
            d.grant_call(bad)
    got = d.grant_call({"terminal": "work", "hosts": TOKEN, "seconds": 60})
    assert got == {"ok": True, "terminal": "work", "hosts": ["forge.example"]}
    assert "tok-" not in str(got), "the answer never holds the token"
    # what runs under that terminal's shell gets it; anything else gets nothing
    monkeypatch.setattr(d, "pane", lambda name: {"pid": os.getpid() if name == "work" else 1})
    assert d.credential_for(os.getpid(), "forge.example") == TOKEN["forge.example"]
    assert d.credential_for(os.getpid(), "other.example") is None
    monkeypatch.setattr(d, "pane", lambda name: {"pid": 999999})
    assert d.credential_for(os.getpid(), "forge.example") is None, "another terminal's shell"
    assert d.revoke_call({"terminal": "work"}) == {"ok": True, "terminal": "work", "revoked": True}
    monkeypatch.setattr(d, "pane", lambda name: {"pid": os.getpid()})
    assert d.credential_for(os.getpid(), "forge.example") is None
    # a grant past its time is gone
    d.grant_call({"terminal": "work", "hosts": TOKEN, "seconds": 60})
    d.grants["work"]["until"] = 0
    assert d.credential_for(os.getpid(), "forge.example") is None and d.grants == {}


def _serving(d, sock):
    """shellboxd's credential socket served from a thread, once it takes a connection. Its
    file appears at bind, before listen, so a file that exists may still refuse one."""
    import socket
    import threading
    threading.Thread(target=d.serve_credentials, daemon=True).start()
    for _ in range(200):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            s.connect(str(sock))
            return
        except OSError:
            threading.Event().wait(0.05)
        finally:
            s.close()
    raise AssertionError(f"{sock} never took a connection")


def test_github_read_gets_with_the_runs_read_token_and_follows_the_pages(d, tmp_path,
                                                                       monkeypatch, capsys):
    """The box's github-read: the read token granted to its run (read:github.com on the
    socket), a GET with it, the next pages followed with --all; with no grant it reads
    without a login and says so. An address off GitHub's API is refused."""
    import importlib.machinery
    import importlib.util
    import os
    from test_shellbox_net_tag import ROOT
    sock = tmp_path / "credential.sock"
    monkeypatch.setattr(d, "CREDENTIAL_SOCK", sock)
    _serving(d, sock)
    loader = importlib.machinery.SourceFileLoader(
        "github_read", str(ROOT / "shellbox" / "etc" / "github-read"))
    g = importlib.util.module_from_spec(importlib.util.spec_from_loader("github_read", loader))
    loader.exec_module(g)
    monkeypatch.setattr(g, "SOCK", str(sock))
    d.grants.clear()
    monkeypatch.setattr(d, "pane", lambda name: {"pid": os.getpid()})
    assert g.token() == "", "no grant"
    read = "rt-" + "y" * 20
    d.grant_call({"terminal": "work", "seconds": 60, "hosts": {
        "read:github.com": {"username": "x-access-token", "password": read}}})
    assert g.token() == read
    first = "https://api.github.com/repos/o/r/stargazers?per_page=100"
    second = "https://api.github.com/repositories/9/stargazers?per_page=100&page=2"
    pages = {first: (b"[1, 2]", f'<{second}>; rel="next"'), second: (b"[3]", "")}
    seen = []

    class Answer:
        def __init__(self, url):
            self.body, link = pages[url]
            self.headers = {"Link": link, "X-RateLimit-Remaining": "4990"}

        def read(self):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def urlopen(req, timeout):
        seen.append((req.get_method(), req.full_url, req.get_header("Authorization"),
                     req.get_header("Accept")))
        return Answer(req.full_url)
    monkeypatch.setattr(g.urllib.request, "urlopen", urlopen)
    assert g.main(["repos/o/r/stargazers", "--star", "--all"]) == 0
    out = capsys.readouterr()
    assert out.out == "[1, 2, 3]\n" and "4990 requests left" in out.err
    assert seen == [("GET", first, f"Bearer {read}", g.STAR),
                    ("GET", second, f"Bearer {read}", g.STAR)]
    d.grants.clear()
    seen.clear()
    assert g.main([first]) == 0
    out = capsys.readouterr()
    assert out.out == "[1, 2]\n" and "no read token for this run" in out.err
    assert seen[0][2] is None, "no login without a grant"
    with pytest.raises(SystemExit):
        g.address("https://example.org/x", False)


def test_gits_helper_gets_the_token_only_under_the_granted_terminal(d, tmp_path, monkeypatch):
    """The helper script as git runs it, against the socket served from a thread."""
    import os
    import sys
    from test_shellbox_net_tag import ROOT
    sock = tmp_path / "credential.sock"
    monkeypatch.setattr(d, "CREDENTIAL_SOCK", sock)
    _serving(d, sock)
    helper = tmp_path / "git-credential-box"
    helper.write_text((ROOT / "shellbox" / "etc" / "git-credential-box").read_text()
                      .replace("/run/shellbox/credential.sock", str(sock)))

    def ask(action="get", host="forge.example"):
        r = subprocess.run([sys.executable, str(helper), action],
                           input=f"protocol=https\nhost={host}\n", capture_output=True,
                           text=True, timeout=10)
        return r.stdout
    d.grants.clear()
    monkeypatch.setattr(d, "pane", lambda name: {"pid": os.getpid()})   # the helper's parent
    assert ask() == "", "no grant"
    d.grant_call({"terminal": "work", "hosts": TOKEN, "seconds": 60})
    assert ask() == "username=someone\npassword=tok-" + "x" * 20 + "\n\n"
    assert ask(host="other.example") == "" and ask("store") == ""
    monkeypatch.setattr(d, "pane", lambda name: {"pid": 999999})
    assert ask() == "", "not under the granted terminal"
    d.grants.clear()
