"""Thin, deterministic wrapper around Git plumbing commands."""
from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

NULL_OID = "0" * 40
MAIN_REF = "refs/heads/main"
_FIXED_DATE = "2027-01-01T00:00:00+0000"
_INHERITED = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_NAMESPACE",
)


class GitError(RuntimeError):
    """A git command failed."""

    def __init__(self, args: Sequence[str], returncode: int, stderr: str) -> None:
        super().__init__(f"git {' '.join(args)} failed ({returncode}): {stderr.strip()}")
        self.returncode = returncode
        self.stderr = stderr


def _environment(extra: Optional[Mapping[str, str]]) -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _INHERITED}
    env.update(
        GIT_AUTHOR_NAME="rtxn", GIT_AUTHOR_EMAIL="rtxn@example.org",
        GIT_COMMITTER_NAME="rtxn", GIT_COMMITTER_EMAIL="rtxn@example.org",
        GIT_AUTHOR_DATE=_FIXED_DATE, GIT_COMMITTER_DATE=_FIXED_DATE,
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
    )
    if extra:
        env.update(extra)
    return env


def git(args: Sequence[str], *, git_dir: Optional[str] = None,
        cwd: Optional[str] = None, stdin: Optional[str] = None,
        extra_env: Optional[Mapping[str, str]] = None,
        check: bool = True) -> subprocess.CompletedProcess:
    """Run git with UTF-8 binary pipes and LF normalization across platforms."""
    cmd = ["git", "-c", "core.autocrlf=false"] + (
        [f"--git-dir={git_dir}"] if git_dir else []
    ) + list(args)
    in_bytes = stdin.encode("utf-8") if stdin is not None else None
    raw = subprocess.run(cmd, cwd=cwd, input=in_bytes, capture_output=True,
                         text=False, env=_environment(extra_env))
    out_text = raw.stdout.decode("utf-8", errors="replace").replace("\r\n", "\n")
    err_text = raw.stderr.decode("utf-8", errors="replace").replace("\r\n", "\n")
    proc: subprocess.CompletedProcess[str] = subprocess.CompletedProcess(
        cmd, raw.returncode, out_text, err_text
    )
    if check and proc.returncode != 0:
        raise GitError(args, proc.returncode, proc.stderr)
    return proc


@dataclass(frozen=True)
class Repo:
    """A Git object database plus refs, addressed explicitly by its git dir."""

    git_dir: str

    def run(self, args: Sequence[str], **kwargs) -> subprocess.CompletedProcess:
        return git(args, git_dir=self.git_dir, **kwargs)

    def resolve(self, rev: str) -> str:
        return self.run(["rev-parse", "--verify", f"{rev}^{{commit}}"]).stdout.strip()

    def blob_at(self, commit: str, path: str) -> str:
        """Blob id of ``path`` in ``commit``; NULL_OID if the path is absent."""
        proc = self.run(["rev-parse", "--verify", "--quiet", f"{commit}:{path}"], check=False)
        return proc.stdout.strip() if proc.returncode == 0 else NULL_OID

    def put_blob(self, content: str) -> str:
        return self.run(["hash-object", "-w", "--stdin"], stdin=content).stdout.strip()

    def get_blob(self, oid: str) -> str:
        return "" if oid == NULL_OID else self.run(["cat-file", "blob", oid]).stdout

    def tree_map(self, commit: str) -> Dict[str, str]:
        """Map every path in ``commit`` to its blob id."""
        out = self.run(["ls-tree", "-r", "-z", "--full-tree", commit]).stdout
        entries = (entry.split("\t", 1) for entry in out.split("\0") if entry)
        return {path: meta.split()[2] for meta, path in entries}

    def changed(self, old: str, new: str) -> Dict[str, Tuple[str, str]]:
        """Paths whose blob differs between two commits -> (old blob, new blob).

        Git compares trees by object id and skips identical subtrees, so the cost
        follows the size of the change, not the size of the repository.
        """
        if old == new:
            return {}
        out = self.run(["diff-tree", "-r", "-z", "--no-renames", "--no-commit-id",
                        old, new]).stdout.split("\0")
        found: Dict[str, Tuple[str, str]] = {}
        for meta, path in zip(out[0::2], out[1::2]):
            fields = meta.split()
            found[path] = (fields[2], fields[3])
        return found

    def cat_blobs(self, oids: Sequence[str]) -> Dict[str, bytes]:
        """Contents of many blobs in one ``git cat-file --batch`` call."""
        wanted = sorted({oid for oid in oids if oid != NULL_OID})
        found: Dict[str, bytes] = {oid: b"" for oid in oids if oid == NULL_OID}
        if not wanted:
            return found
        proc = subprocess.run(["git", f"--git-dir={self.git_dir}", "cat-file", "--batch"],
                              input="\n".join(wanted).encode() + b"\n",
                              capture_output=True, env=_environment(None), check=True)
        data, pos = proc.stdout, 0
        for oid in wanted:
            end = data.index(b"\n", pos)
            size = int(data[pos:end].split()[2])
            found[oid] = data[end + 1:end + 1 + size]
            pos = end + 2 + size
        return found

    def grep(self, commit: str, needle: str) -> List[str]:
        """Paths in ``commit`` whose content contains ``needle`` (a predicate read)."""
        proc = self.run(["grep", "-l", "-z", "-F", "-e", needle, commit], check=False)
        if proc.returncode == 1:
            return []
        if proc.returncode != 0:
            raise GitError(["grep", needle], proc.returncode, proc.stderr)
        prefix = f"{commit}:"
        return sorted(name[len(prefix):] if name.startswith(prefix) else name
                      for name in proc.stdout.split("\0") if name)

    def build_commit(self, parent: Optional[str], files: Mapping[str, str],
                     message: str) -> str:
        """Create a commit = ``parent`` tree overlaid with ``files`` (path -> blob)."""
        with tempfile.TemporaryDirectory() as tmp:
            env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
            self.run(["read-tree", parent] if parent else ["read-tree", "--empty"], extra_env=env)
            for path, blob in sorted(files.items()):
                self.run(["update-index", "--add", "--cacheinfo", f"100644,{blob},{path}"],
                         extra_env=env)
            tree = self.run(["write-tree"], extra_env=env).stdout.strip()
        args = ["commit-tree", tree, "-m", message] + (["-p", parent] if parent else [])
        return self.run(args).stdout.strip()

    def cas_ref(self, ref: str, new: str, old: str) -> Tuple[bool, str]:
        """Atomically move ``ref`` from ``old`` to ``new`` (compare-and-swap)."""
        proc = self.run(["update-ref", ref, new, old], check=False)
        return proc.returncode == 0, proc.stderr.strip()

    def is_ancestor(self, ancestor: str, descendant: str) -> bool:
        proc = self.run(["merge-base", "--is-ancestor", ancestor, descendant], check=False)
        return proc.returncode == 0

    def merge_blobs(self, ours: str, base: str, theirs: str) -> Tuple[str, bool]:
        """Three-way merge of blob contents; returns (text, clean)."""
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for name, oid in (("ours", ours), ("base", base), ("theirs", theirs)):
                path = os.path.join(tmp, name)
                with open(path, "w", encoding="utf-8", newline="") as handle:
                    handle.write(self.get_blob(oid))
                paths.append(path)
            proc = git(["merge-file", "-p", "-L", "tentative", "-L", "snapshot",
                        "-L", "main"] + paths, check=False)
        if not 0 <= proc.returncode < 128:
            raise GitError(["merge-file"], proc.returncode, proc.stderr)
        return proc.stdout, proc.returncode == 0
