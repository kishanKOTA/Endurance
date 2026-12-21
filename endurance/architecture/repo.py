"""Read-only repository inventory.

Walks a repository without following symlinks or executing anything from it,
and maps files to languages by extension. Repository content is untrusted data.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "MAX_FILE_BYTES",
    "SKIP_DIRS",
    "RepoFile",
    "RepoInventory",
    "SkippedPath",
    "git_revision",
    "language_for",
    "read_bytes",
    "walk_repo",
]

MAX_FILE_BYTES = 1_000_000

SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git", ".hg", ".svn", ".endurance",
        "node_modules", "bower_components",
        ".venv", "venv", "env", ".env", "virtualenv", ".tox", ".nox", ".conda",
        "__pycache__", ".mypy_cache", ".pytest_cache", ".ruff_cache", ".ipynb_checkpoints",
        "build", "dist", "target", "out", ".next", ".nuxt", ".svelte-kit", ".turbo",
        ".gradle", ".terraform", ".eggs", "site-packages", "coverage", "htmlcov",
        ".idea", ".vscode",
    }
)

_EXTENSIONS: dict[str, str] = {
    ".py": "python", ".pyi": "python",
    ".ts": "typescript", ".tsx": "typescript", ".mts": "typescript", ".cts": "typescript",
    ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript", ".cjs": "javascript",
    ".go": "go", ".rs": "rust", ".java": "java", ".kt": "kotlin", ".kts": "kotlin",
    ".scala": "scala", ".rb": "ruby", ".php": "php", ".cs": "csharp",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp", ".cxx": "cpp", ".hpp": "cpp",
    ".swift": "swift", ".m": "objective-c", ".dart": "dart",
    ".sol": "solidity", ".vy": "vyper",
    ".tf": "terraform", ".tfvars": "terraform", ".hcl": "hcl",
    ".sql": "sql", ".sh": "shell", ".bash": "shell", ".ps1": "powershell",
    ".html": "html", ".htm": "html", ".css": "css", ".scss": "css", ".vue": "vue", ".svelte": "svelte",
    ".yaml": "yaml", ".yml": "yaml", ".json": "json", ".toml": "toml", ".ini": "ini", ".cfg": "ini",
    ".md": "markdown", ".rst": "restructuredtext", ".ipynb": "jupyter",
}

_FILENAMES: dict[str, str] = {
    "dockerfile": "dockerfile",
    "containerfile": "dockerfile",
    "makefile": "make",
}


def language_for(path: Path | str) -> str | None:
    p = Path(path)
    name = p.name.lower()
    if name in _FILENAMES:
        return _FILENAMES[name]
    if name.startswith("dockerfile.") or name.endswith(".dockerfile"):
        return "dockerfile"
    return _EXTENSIONS.get(p.suffix.lower())


@dataclass(frozen=True)
class RepoFile:
    path: str
    """Repository-relative POSIX path."""
    abs_path: Path
    size: int
    language: str | None


@dataclass(frozen=True)
class SkippedPath:
    path: str
    reason: str


@dataclass
class RepoInventory:
    root: Path
    files: list[RepoFile] = field(default_factory=list)
    skipped: list[SkippedPath] = field(default_factory=list)

    @property
    def languages(self) -> dict[str, int]:
        counts = Counter(f.language for f in self.files if f.language)
        return dict(sorted(counts.items()))

    def by_language(self, language: str) -> list[RepoFile]:
        return [f for f in self.files if f.language == language]


def _is_link(entry: os.DirEntry[str]) -> bool:
    if entry.is_symlink():
        return True
    is_junction = getattr(entry, "is_junction", None)  # Python 3.12+, Windows junctions
    return bool(is_junction and is_junction())


def _is_virtualenv(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "pyvenv.cfg"))


def walk_repo(root: str | Path, max_file_bytes: int = MAX_FILE_BYTES) -> RepoInventory:
    """Inventory a repository. Never follows links, never reads file contents."""
    root = Path(root).resolve()
    inv = RepoInventory(root=root)
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = sorted(os.scandir(current), key=lambda e: e.name)
        except OSError as exc:
            inv.skipped.append(SkippedPath(_rel(root, Path(current)), f"unreadable directory: {exc.strerror}"))
            continue
        dirs: list[Path] = []
        for entry in entries:
            rel = _rel(root, Path(entry.path))
            try:
                if _is_link(entry):
                    inv.skipped.append(SkippedPath(rel, "symlink"))
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in SKIP_DIRS or entry.name.endswith(".egg-info"):
                        inv.skipped.append(SkippedPath(rel, "excluded directory"))
                    elif _is_virtualenv(entry.path):
                        inv.skipped.append(SkippedPath(rel, "virtual environment"))
                    else:
                        dirs.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    inv.skipped.append(SkippedPath(rel, "not a regular file"))
                    continue
                size = entry.stat(follow_symlinks=False).st_size
            except OSError as exc:
                inv.skipped.append(SkippedPath(rel, f"unreadable: {exc.strerror}"))
                continue
            if size > max_file_bytes:
                inv.skipped.append(SkippedPath(rel, f"larger than {max_file_bytes} bytes"))
                continue
            inv.files.append(RepoFile(rel, Path(entry.path), size, language_for(entry.name)))
        stack.extend(reversed(dirs))
    inv.files.sort(key=lambda f: f.path)
    return inv


def _rel(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix() or "."
    except ValueError:
        return path.as_posix()


def read_bytes(file: RepoFile, max_file_bytes: int = MAX_FILE_BYTES) -> bytes:
    """Read a file found by ``walk_repo``, refusing links and oversized files at read time."""
    p = file.abs_path
    if p.is_symlink():
        raise OSError(f"refusing to read symlink {file.path}")
    with open(p, "rb") as fh:
        data = fh.read(max_file_bytes + 1)
    if len(data) > max_file_bytes:
        raise OSError(f"{file.path} grew beyond {max_file_bytes} bytes")
    return data


# --------------------------------------------------------------------------- #
# git
# --------------------------------------------------------------------------- #

# Repository-local git config is untrusted: neutralise settings that make
# read-only commands execute programs, and stop `status` from writing the index.
_GIT_HARDENING = (
    "-c", "core.fsmonitor=false",
    "-c", f"core.hooksPath={os.devnull}",
    "-c", "core.untrackedCache=false",
    "-c", "protocol.allow=never",
)


def _git(root: Path, *args: str) -> str | None:
    exe = shutil.which("git")
    if exe is None:
        return None
    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0"}
    try:
        proc = subprocess.run(
            [exe, *_GIT_HARDENING, "-C", str(root), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            env=env,
            check=False,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def git_revision(root: str | Path) -> str | None:
    """HEAD commit, with ``+dirty`` if the working tree has uncommitted changes.

    Returns ``None`` when ``root`` is not a git checkout, has no commits, or git
    is unavailable. Endurance's own ``.endurance/`` directory is ignored when
    checking for changes. If the status check itself fails, the revision is
    reported as dirty: a clean tree is never claimed without evidence.
    """
    root = Path(root)
    head = _git(root, "rev-parse", "--verify", "HEAD")
    if head is None:
        return None
    revision = head.strip()
    status = _git(root, "status", "--porcelain", "--untracked-files=normal", "--", ".", ":(exclude).endurance")
    if status is None or status.strip():
        return f"{revision}+dirty"
    return revision
