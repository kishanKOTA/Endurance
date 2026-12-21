import os
import shutil
import subprocess

import pytest

from endurance.architecture.repo import MAX_FILE_BYTES, git_revision, language_for, walk_repo


def _make(root, files: dict[str, str | bytes]):
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            p.write_bytes(content)
        else:
            p.write_text(content, encoding="utf-8")


def test_walk_skips_excluded_dirs_and_maps_languages(tmp_path):
    _make(tmp_path, {
        "app/main.py": "x = 1\n",
        "web/index.ts": "export {}\n",
        "web/App.tsx": "export {}\n",
        "Dockerfile": "FROM python:3.12\n",
        "infra/main.tf": "",
        "node_modules/lib/index.js": "",
        ".git/config": "",
        ".venv/lib/x.py": "",
        "myenv/pyvenv.cfg": "home = x",  # virtualenv with a non-standard name
        "myenv/lib/y.py": "",
        "build/out.py": "",
        ".endurance/endurance.db": "",
        "pkg.egg-info/PKG-INFO": "",
    })
    inv = walk_repo(tmp_path)
    paths = {f.path for f in inv.files}
    assert paths == {"app/main.py", "web/index.ts", "web/App.tsx", "Dockerfile", "infra/main.tf"}
    assert inv.languages == {"dockerfile": 1, "python": 1, "terraform": 1, "typescript": 2}
    reasons = {s.path: s.reason for s in inv.skipped}
    assert reasons["node_modules"] == "excluded directory"
    assert reasons["myenv"] == "virtual environment"
    assert reasons[".endurance"] == "excluded directory"


def test_large_files_are_skipped(tmp_path):
    _make(tmp_path, {"big.py": b"#" * (MAX_FILE_BYTES + 1), "small.py": b"x = 1\n"})
    inv = walk_repo(tmp_path)
    assert [f.path for f in inv.files] == ["small.py"]
    assert any(s.path == "big.py" and "larger than" in s.reason for s in inv.skipped)


def test_symlinks_are_not_followed(tmp_path):
    outside = tmp_path / "outside"
    _make(outside, {"secret.py": "TOKEN = 'x'\n"})
    repo = tmp_path / "repo"
    _make(repo, {"app.py": "x = 1\n"})
    try:
        os.symlink(outside / "secret.py", repo / "link.py")
        os.symlink(outside, repo / "linkdir", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("creating symlinks is not permitted on this system")
    inv = walk_repo(repo)
    assert [f.path for f in inv.files] == ["app.py"]
    assert {s.path for s in inv.skipped if s.reason == "symlink"} == {"link.py", "linkdir"}


@pytest.mark.parametrize(
    "name, lang",
    [("a.py", "python"), ("b.TSX", "typescript"), ("Dockerfile", "dockerfile"),
     ("Dockerfile.prod", "dockerfile"), ("api.dockerfile", "dockerfile"), ("x.sol", "solidity"), ("README", None)],
)
def test_language_for(name, lang):
    assert language_for(name) == lang


# --------------------------------------------------------------------------- git

needs_git = pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")


def _git(repo, *args):
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false",
         "-C", str(repo), *args],
        check=True, capture_output=True,
    )


@needs_git
def test_git_revision_clean_dirty_and_ignores_endurance_dir(tmp_path):
    _make(tmp_path, {"a.py": "x = 1\n"})
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-q", "-m", "init")

    rev = git_revision(tmp_path)
    assert rev is not None and len(rev) == 40 and "+" not in rev

    (tmp_path / ".endurance").mkdir()
    (tmp_path / ".endurance" / "endurance.db").write_bytes(b"x")
    assert git_revision(tmp_path) == rev  # Endurance's own state is not a change

    (tmp_path / "a.py").write_text("x = 2\n", encoding="utf-8")
    assert git_revision(tmp_path) == f"{rev}+dirty"


@needs_git
def test_git_revision_untracked_file_is_dirty(tmp_path):
    _make(tmp_path, {"a.py": "x = 1\n"})
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-q", "-m", "init")
    (tmp_path / "new.py").write_text("", encoding="utf-8")
    assert git_revision(tmp_path).endswith("+dirty")


def test_git_revision_none_outside_a_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CEILING_DIRECTORIES", str(tmp_path.parent))
    assert git_revision(tmp_path) is None
