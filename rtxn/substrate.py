"""Pluggable workspace data substrates (Git, pure Filesystem, and custom extensions).

The relational control plane (``rtxn.store``) stores only object paths and immutable
version digests. A ``WorkspaceSubstrate`` supplies the three data-plane primitives:

1. ``scan()``     -- map each tracked/eligible object path to its content digest;
2. ``get_text()`` -- recover historical UTF-8 text of a digest to render unified diffs;
3. ``gc_blobs()`` -- reclaim cached content blobs no longer referenced by live holders.

Built-in drivers auto-select ``GitSubstrate`` inside Git repositories/worktrees and
fall back to ``FilesystemSubstrate`` (storing compressed content-addressed blobs under
``~/.rtxn/workspaces/`` so non-Git folders stay clean). External backends (e.g., S3,
LakeFS, or versioned DBMS tables) can register via ``register_substrate_driver()``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import stat
import subprocess
import tempfile
import threading
import time
import zlib
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from .gitstore import NULL_OID, GitError, Repo, _environment, git

logger = logging.getLogger("rtxn.substrate")

HOME_ENV = "RTXN_HOME"
SUBSTRATE_ENV = "RTXN_SUBSTRATE"
STAT_CACHE_FILE = "stat_cache.json"
SUBSTRATE_META_FILE = "substrate.json"
MARKER_FILE = ".rtxn-root"
MAX_INLINE_BLOB_BYTES = 4 * 1024 * 1024
MAX_DECOMPRESS_BYTES = 8 * 1024 * 1024
FAST_HASH_MAX_BYTES = 65536
SAFE_STAT_AGE_NS = 2_000_000_000
EMPTY_FS_OID = hashlib.sha256(b"fsblob\0").hexdigest()

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_GIT_OID_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")
_URI_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")

IGNORED_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".rtxn",
        ".ssh",
        ".aws",
        ".gnupg",
        ".kube",
        ".copilot",
        ".config",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        ".venv",
        "venv",
        ".tox",
        ".nox",
        ".eggs",
        ".idea",
        ".vscode",
        "_acceptance",
    }
)
_IGNORED_NAMES: frozenset[str] = frozenset(
    {
        ".DS_Store",
        "Thumbs.db",
        MARKER_FILE,
        "rtxn.lock",
        "shared.lock",
        "publish.lock",
        "worktree.lock",
    }
)
STATE_ROOT_DIRS: frozenset[str] = frozenset({"blobs", "gc", "hooks", "validator"})
STATE_ROOT_ARTIFACTS: frozenset[str] = frozenset(
    {
        "txn.db",
        STAT_CACHE_FILE,
        SUBSTRATE_META_FILE,
        "workspace.json",
        "workspaces.json",
        "store.url",
    }
)
_NEVER_WORKSPACE_DIRS: frozenset[str] = frozenset(
    {".git", ".hg", ".svn", ".rtxn", ".ssh", ".aws", ".gnupg", ".kube", ".copilot"}
)
_IGNORED_SUFFIXES: tuple[str, ...] = (
    ".pyc",
    ".pyo",
    ".tmp",
    ".swp",
    ".swo",
    "-wal",
    "-shm",
    "-journal",
)
_FORBIDDEN_ROOTS: frozenset[str] = frozenset(
    {"/", "/var", "/private", "/private/var", "/Users", "/home"}
)
_FORBIDDEN_SUBTREES: tuple[str, ...] = ("/etc", "/private/etc", "/proc", "/sys", "/dev")


@dataclass(frozen=True)
class BlobGcStats:
    """Result of sweeping unreachable substrate blobs."""

    deleted_blobs: int = 0
    reclaimed_bytes: int = 0


@runtime_checkable
class WorkspaceSubstrate(Protocol):
    """Data-plane interface decouplable from the SQLite/PostgreSQL control plane."""

    @property
    def kind(self) -> str:
        """Stable identifier of the substrate backend (e.g., 'git', 'filesystem')."""
        ...

    @property
    def workspace(self) -> str:
        """Canonical root path or URI of the workspace."""
        ...

    @property
    def state_root(self) -> str:
        """Directory holding control-plane files (txn.db, locks, caches)."""
        ...

    def head_id(self) -> str:
        """Current baseline snapshot identifier (or NULL_OID when unversioned)."""
        ...

    def scan(self) -> dict[str, str]:
        """Map relative object paths in the workspace to immutable content digests."""
        ...

    def get_text(self, oid: str) -> str:
        """Return historical UTF-8 text for ``oid``, or empty string if unavailable."""
        ...

    def gc_blobs(self, live_oids: AbstractSet[str], dry_run: bool = False) -> BlobGcStats:
        """Sweep unreachable cached blobs not present in ``live_oids``."""
        ...


@runtime_checkable
class SubstrateDriver(Protocol):
    """Pluggable detector/factory registered in priority order."""

    @property
    def name(self) -> str: ...

    @property
    def priority(self) -> int: ...

    def probe(self, cwd: str) -> WorkspaceSubstrate | None: ...


# ------------------------------------------------------------------ Helpers
def is_uri_workspace(value: str) -> bool:
    return bool(_URI_SCHEME_RE.match(value))


def same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right))


def is_strict_subpath(child: str, parent: str) -> bool:
    nc = os.path.normcase(os.path.normpath(child))
    np = os.path.normcase(os.path.normpath(parent))
    if nc == np:
        return False
    try:
        return os.path.commonpath([nc, np]) == np
    except ValueError:
        return False


def same_or_subpath(child: str, parent: str) -> bool:
    return same_path(child, parent) or is_strict_subpath(child, parent)


def has_workspace_marker(dir_path: str) -> bool:
    for rel in (
        (MARKER_FILE,),
        (".github", "hooks", "rtxn.json"),
        (".claude", "settings.local.json"),
        (".codex", "hooks.json"),
        (".cursor", "hooks.json"),
    ):
        if os.path.isfile(os.path.join(dir_path, *rel)):
            return True
    return False


def rtxn_home_dir() -> str:
    raw = os.environ.get(HOME_ENV) or "~/.rtxn"
    return os.path.realpath(os.path.expanduser(raw))


def ensure_private_dir(path: str) -> None:
    abs_path = os.path.abspath(path)
    home = rtxn_home_dir()
    ws_parent = os.path.join(home, "workspaces")
    targets: list[str] = []
    if same_or_subpath(abs_path, home):
        targets.append(home)
        if same_or_subpath(abs_path, ws_parent):
            targets.append(ws_parent)
    if not any(same_path(abs_path, t) for t in targets):
        targets.append(abs_path)
    for target in targets:
        os.makedirs(target, mode=0o700, exist_ok=True)
        if os.name != "nt":
            with contextlib.suppress(OSError):
                if not os.path.islink(target):
                    os.chmod(target, 0o700)


def git_worktree_info(cwd: str) -> tuple[str, str] | None:
    """Return ``(worktree_toplevel, git_common_dir)`` if ``cwd`` is inside a Git repo."""
    if is_uri_workspace(cwd) or not os.path.isdir(cwd):
        return None
    cwd_real = os.path.realpath(cwd)
    try:
        out = git(["rev-parse", "--show-toplevel", "--git-common-dir"], cwd=cwd_real, check=False)
    except (OSError, GitError):
        return None
    if out.returncode != 0:
        return None
    lines = [ln.rstrip("\r\n") for ln in out.stdout.splitlines() if ln.rstrip("\r\n")]
    if len(lines) < 2:
        return None
    top = os.path.realpath(lines[0])
    common_raw = lines[1]
    common = (
        os.path.realpath(common_raw)
        if os.path.isabs(common_raw)
        else os.path.realpath(os.path.join(cwd_real, common_raw))
    )
    return top, common


def atomic_write_bytes(
    dest: str,
    payload: bytes,
    mode: int = 0o600,
    fsync: bool = True,
) -> None:
    parent = os.path.dirname(os.path.abspath(dest))
    if (mode & 0o077) == 0:
        ensure_private_dir(parent)
    else:
        os.makedirs(parent, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=parent, suffix=".tmp")
    closed = False
    try:
        with os.fdopen(fd, "wb") as handle:
            closed = True
            handle.write(payload)
            handle.flush()
            if fsync:
                os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, dest)
    except BaseException:
        if not closed:
            os.close(fd)
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _load_json_quiet(path: str) -> dict[str, Any]:
    try:
        if os.path.islink(path):
            return {}
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_substrate_meta(substrate: WorkspaceSubstrate) -> None:
    if not os.path.isdir(substrate.state_root):
        return
    meta: dict[str, str] = {"kind": substrate.kind, "workspace": substrate.workspace}
    if isinstance(substrate, GitSubstrate):
        meta["git_dir"] = substrate.git_dir
    try:
        atomic_write_bytes(
            os.path.join(substrate.state_root, SUBSTRATE_META_FILE),
            (json.dumps(meta, indent=2, sort_keys=True) + "\n").encode("utf-8"),
            mode=0o600,
        )
    except OSError as exc:
        logger.debug("Substrate metadata write skipped: %s", exc)


@runtime_checkable
class _OptionalTextSubstrate(Protocol):
    def read_text_opt(self, oid: str) -> str | None: ...


@dataclass(frozen=True)
class _ScopedSubstrate:
    """Wraps a custom ``WorkspaceSubstrate`` to override ``state_root`` cleanly."""

    inner: WorkspaceSubstrate
    state_root: str

    @property
    def kind(self) -> str:
        return self.inner.kind

    @property
    def workspace(self) -> str:
        return self.inner.workspace

    def head_id(self) -> str:
        return self.inner.head_id()

    def scan(self) -> dict[str, str]:
        return self.inner.scan()

    def get_text(self, oid: str) -> str:
        return self.inner.get_text(oid)

    def read_text_opt(self, oid: str) -> str | None:
        if isinstance(self.inner, _OptionalTextSubstrate):
            return self.inner.read_text_opt(oid)
        return self.inner.get_text(oid)

    def gc_blobs(self, live_oids: AbstractSet[str], dry_run: bool = False) -> BlobGcStats:
        return self.inner.gc_blobs(live_oids, dry_run=dry_run)


def with_state_root(substrate: WorkspaceSubstrate, state_root: str) -> WorkspaceSubstrate:
    abs_root = os.path.realpath(state_root)
    if same_path(substrate.state_root, abs_root):
        return substrate
    if isinstance(substrate, GitSubstrate):
        return GitSubstrate(
            workspace=substrate.workspace,
            state_root=abs_root,
            git_dir=substrate.git_dir,
        )
    if isinstance(substrate, FilesystemSubstrate):
        return FilesystemSubstrate(workspace=substrate.workspace, state_root=abs_root)
    return _ScopedSubstrate(inner=substrate, state_root=abs_root)


def load_substrate_from_state_root(state_root: str) -> WorkspaceSubstrate | None:
    abs_root = os.path.realpath(state_root)
    meta = _load_json_quiet(os.path.join(abs_root, SUBSTRATE_META_FILE))
    kind = str(meta.get("kind") or "")
    ws = str(meta.get("workspace") or "")
    if kind == "git" and ws and meta.get("git_dir"):
        return GitSubstrate(workspace=ws, state_root=abs_root, git_dir=str(meta["git_dir"]))
    if kind == "filesystem" and ws:
        return FilesystemSubstrate(workspace=ws, state_root=abs_root)
    if kind and ws:
        for drv in registered_substrate_drivers():
            if drv.name == kind:
                probed = drv.probe(ws)
                if probed is not None:
                    return with_state_root(probed, abs_root)
        return None
    if not kind and os.path.isdir(os.path.join(abs_root, "blobs")) and ws:
        return FilesystemSubstrate(workspace=ws, state_root=abs_root)
    parent = os.path.dirname(abs_root)
    if os.path.basename(abs_root) == "rtxn" and os.path.isdir(os.path.join(parent, "objects")):
        info = git_worktree_info(os.path.dirname(parent))
        ws_top = info[0] if info else os.path.dirname(parent)
        return GitSubstrate(workspace=ws_top, state_root=abs_root, git_dir=parent)
    return None


# ------------------------------------------------------------------ Git Substrate
@dataclass(frozen=True)
class GitSubstrate:
    """Git-backed substrate storing blobs in ``.git/objects``."""

    workspace: str
    state_root: str
    git_dir: str
    kind: str = "git"

    @property
    def repo(self) -> Repo:
        return Repo(self.git_dir)

    def head_id(self) -> str:
        try:
            cp = git(["rev-parse", "HEAD"], cwd=self.workspace, check=False)
        except (OSError, GitError):
            return NULL_OID
        return cp.stdout.strip() if cp.returncode == 0 and cp.stdout.strip() else NULL_OID

    def scan(self) -> dict[str, str]:
        ws_real = os.path.realpath(self.workspace)
        out = git(
            ["ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=self.workspace,
        ).stdout
        valid_paths: list[str] = []
        for rel in sorted(set(out.split("\0"))):
            if not rel or rel.startswith(".git/") or "\n" in rel or "\r" in rel:
                continue
            full = os.path.join(self.workspace, *rel.split("/"))
            if os.path.islink(full) or not os.path.isfile(full):
                continue
            if not is_strict_subpath(os.path.realpath(full), ws_real):
                continue
            valid_paths.append(rel)
        if not valid_paths:
            return {}
        oids = git(
            ["hash-object", "-w", "--stdin-paths"],
            cwd=self.workspace,
            stdin="\n".join(valid_paths) + "\n",
        ).stdout.split()
        if len(oids) != len(valid_paths):
            raise RuntimeError(f"hash-object count mismatch ({len(oids)} != {len(valid_paths)})")
        return dict(zip(valid_paths, oids))

    def read_text_opt(self, oid: str) -> str | None:
        if not oid or oid == NULL_OID or not _GIT_OID_RE.fullmatch(oid):
            return None
        try:
            sz_proc = subprocess.run(
                ["git", f"--git-dir={self.git_dir}", "cat-file", "-s", oid],
                capture_output=True,
                text=True,
                env=_environment(None),
                check=False,
            )
            if sz_proc.returncode != 0:
                return None
            size = int(sz_proc.stdout.strip())
            if size > MAX_DECOMPRESS_BYTES:
                return None
            if size == 0:
                return ""
            raw_proc = subprocess.run(
                ["git", f"--git-dir={self.git_dir}", "cat-file", "blob", oid],
                capture_output=True,
                env=_environment(None),
                check=False,
            )
            if raw_proc.returncode != 0 or b"\0" in raw_proc.stdout:
                return None
            return raw_proc.stdout.decode("utf-8")
        except (OSError, ValueError, UnicodeDecodeError) as exc:
            logger.debug("Git blob decode skipped for %s: %s", oid, exc)
            return None

    def get_text(self, oid: str) -> str:
        res = self.read_text_opt(oid)
        return res if res is not None else ""

    def gc_blobs(self, live_oids: AbstractSet[str], dry_run: bool = False) -> BlobGcStats:
        del live_oids, dry_run
        return BlobGcStats(0, 0)


# ------------------------------------------------------------------ Filesystem Substrate
def fs_state_root_for(workspace: str, home: str | None = None) -> str:
    """Deterministic external state directory under ``~/.rtxn/workspaces/``."""
    ws_real = os.path.realpath(workspace)
    base_home = os.path.realpath(home) if home else rtxn_home_dir()
    raw_name = os.path.basename(ws_real) or "root"
    slug = _SLUG_RE.sub("_", raw_name).strip("._-")[:24] or "ws"
    digest = hashlib.sha256(ws_real.encode("utf-8")).hexdigest()[:16]
    return os.path.join(base_home, "workspaces", f"{slug}-{digest}")


def _is_ignored_rel(rel_posix: str, filename: str) -> bool:
    if filename in _IGNORED_NAMES or filename.endswith(_IGNORED_SUFFIXES):
        return True
    return rel_posix.startswith(".github/hooks/")


@dataclass(frozen=True)
class FilesystemSubstrate:
    """Git-free filesystem substrate with compressed content-addressed text snapshots."""

    workspace: str
    state_root: str
    kind: str = "filesystem"

    @property
    def blobs_dir(self) -> str:
        return os.path.join(self.state_root, "blobs")

    def _blob_path(self, oid: str) -> str | None:
        if not _HEX64_RE.fullmatch(oid):
            return None
        return os.path.join(self.blobs_dir, oid[:2], f"{oid[2:]}.zlib")

    def head_id(self) -> str:
        return "fs"

    def _hash_and_cache_fd(
        self,
        full_path: str,
        expected_st: os.stat_result,
    ) -> tuple[str, bool, os.stat_result, os.stat_result] | None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(full_path, flags)
        try:
            fst = os.fstat(fd)
            if (
                not stat.S_ISREG(fst.st_mode)
                or fst.st_ino != expected_st.st_ino
                or fst.st_dev != expected_st.st_dev
            ):
                os.close(fd)
                return None
            handle = os.fdopen(fd, "rb")
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise

        with handle:
            head_bytes = handle.read(MAX_INLINE_BLOB_BYTES + 1)
            if len(head_bytes) > MAX_INLINE_BLOB_BYTES:
                hasher = hashlib.sha256(b"fsblob\0")
                hasher.update(head_bytes)
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    hasher.update(chunk)
                post_st = os.fstat(handle.fileno())
                return hasher.hexdigest(), False, fst, post_st

            post_st = os.fstat(handle.fileno())

        oid = hashlib.sha256(b"fsblob\0" + head_bytes).hexdigest()
        if b"\0" in head_bytes:
            return oid, False, fst, post_st
        try:
            head_bytes.decode("utf-8")
        except UnicodeDecodeError:
            return oid, False, fst, post_st
        blob_file = self._blob_path(oid)
        if (
            blob_file is not None
            and not os.path.islink(blob_file)
            and not os.path.isfile(blob_file)
        ):
            ensure_private_dir(self.state_root)
            ensure_private_dir(self.blobs_dir)
            atomic_write_bytes(
                blob_file,
                zlib.compress(head_bytes, level=1),
                mode=0o600,
                fsync=False,
            )
        return oid, True, fst, post_st

    def scan(self, persist_cache: bool = True) -> dict[str, str]:
        ws_real = os.path.realpath(self.workspace)
        if not os.path.isdir(ws_real):
            return {}
        state_real = os.path.realpath(self.state_root)
        state_in_ws = is_strict_subpath(state_real, ws_real)
        same_root = same_path(state_real, ws_real)
        cache_path = os.path.join(self.state_root, STAT_CACHE_FILE)
        prev_cache = _load_json_quiet(cache_path) if persist_cache else {}
        next_cache: dict[str, list[Any]] = {}
        found: dict[str, str] = {}
        now_ns = time.time_ns()

        for cur_root, dirs, files in os.walk(ws_real, topdown=True, followlinks=False):
            at_ws_root = same_path(cur_root, ws_real)
            kept_dirs: list[str] = []
            for dname in sorted(dirs):
                if dname in IGNORED_DIRS or "\n" in dname or "\r" in dname:
                    continue
                if same_root and at_ws_root and dname in STATE_ROOT_DIRS:
                    continue
                dfull = os.path.join(cur_root, dname)
                if os.path.islink(dfull):
                    continue
                if state_in_ws and same_or_subpath(dfull, state_real):
                    continue
                if os.path.exists(os.path.join(dfull, ".git")):
                    continue
                kept_dirs.append(dname)
            dirs[:] = kept_dirs

            for fname in sorted(files):
                if "\n" in fname or "\r" in fname or "\0" in fname:
                    continue
                if same_root and at_ws_root and fname in STATE_ROOT_ARTIFACTS:
                    continue
                full = os.path.join(cur_root, fname)
                if os.path.islink(full):
                    continue
                if state_in_ws and same_or_subpath(full, state_real):
                    continue
                try:
                    st = os.lstat(full)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                rel = os.path.relpath(full, ws_real).replace(os.sep, "/")
                if _is_ignored_rel(rel, fname):
                    continue

                entry = prev_cache.get(rel)
                latest_touch_ns = max(st.st_mtime_ns, st.st_ctime_ns)
                if (
                    isinstance(entry, list)
                    and len(entry) == 7
                    and entry[0] == st.st_mtime_ns
                    and entry[1] == st.st_ctime_ns
                    and entry[2] == st.st_size
                    and entry[3] == st.st_ino
                    and entry[4] == st.st_dev
                    and st.st_size > FAST_HASH_MAX_BYTES
                    and (now_ns - latest_touch_ns) > SAFE_STAT_AGE_NS
                    and isinstance(entry[5], str)
                    and bool(_HEX64_RE.fullmatch(entry[5]))
                ):
                    cached_oid = entry[5]
                    cached_is_text = bool(entry[6])
                    bpath = self._blob_path(cached_oid)
                    if not cached_is_text or (
                        bpath is not None and not os.path.islink(bpath) and os.path.isfile(bpath)
                    ):
                        found[rel] = cached_oid
                        next_cache[rel] = entry
                        continue

                try:
                    res = self._hash_and_cache_fd(full, st)
                except OSError:
                    continue
                if res is None:
                    continue
                oid, is_text, pre_st, post_st = res
                found[rel] = oid
                stable_stat = (
                    pre_st.st_mtime_ns == post_st.st_mtime_ns
                    and pre_st.st_ctime_ns == post_st.st_ctime_ns
                    and pre_st.st_size == post_st.st_size
                )
                post_touch_ns = max(post_st.st_mtime_ns, post_st.st_ctime_ns)
                if (
                    stable_stat
                    and post_st.st_size > FAST_HASH_MAX_BYTES
                    and (now_ns - post_touch_ns) > SAFE_STAT_AGE_NS
                ):
                    next_cache[rel] = [
                        post_st.st_mtime_ns,
                        post_st.st_ctime_ns,
                        post_st.st_size,
                        post_st.st_ino,
                        post_st.st_dev,
                        oid,
                        is_text,
                    ]

        if persist_cache and os.path.isdir(self.state_root):
            try:
                atomic_write_bytes(
                    cache_path,
                    (json.dumps(next_cache, separators=(",", ":"), sort_keys=True) + "\n").encode(
                        "utf-8"
                    ),
                    mode=0o600,
                )
            except OSError as exc:
                logger.debug("Stat cache update skipped: %s", exc)
        return found

    def read_text_opt(self, oid: str) -> str | None:
        if oid == EMPTY_FS_OID:
            return ""
        blob_file = self._blob_path(oid)
        if blob_file is None or os.path.islink(blob_file) or not os.path.isfile(blob_file):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(blob_file, flags)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    os.close(fd)
                    return None
                handle = os.fdopen(fd, "rb")
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(fd)
                raise
            with handle:
                compressed = handle.read(MAX_DECOMPRESS_BYTES + 1024)
            decomp = zlib.decompressobj()
            raw = decomp.decompress(compressed, MAX_DECOMPRESS_BYTES + 1)
            if decomp.unconsumed_tail or not decomp.eof or decomp.unused_data:
                return None
            raw += decomp.flush()
            if len(raw) > MAX_DECOMPRESS_BYTES or b"\0" in raw:
                return None
            if hashlib.sha256(b"fsblob\0" + raw).hexdigest() != oid:
                return None
            return raw.decode("utf-8")
        except (OSError, zlib.error, UnicodeDecodeError) as exc:
            logger.debug("Filesystem blob decode failed for %s: %s", oid, exc)
            return None

    def get_text(self, oid: str) -> str:
        res = self.read_text_opt(oid)
        return res if res is not None else ""

    def blobs_disk_bytes(self) -> int:
        if not os.path.isdir(self.blobs_dir) or os.path.islink(self.blobs_dir):
            return 0
        total = 0
        for shard in os.listdir(self.blobs_dir):
            sdir = os.path.join(self.blobs_dir, shard)
            if len(shard) != 2 or os.path.islink(sdir) or not os.path.isdir(sdir):
                continue
            for fname in os.listdir(sdir):
                if not fname.endswith(".zlib"):
                    continue
                fpath = os.path.join(sdir, fname)
                if not os.path.islink(fpath) and os.path.isfile(fpath):
                    try:
                        total += os.path.getsize(fpath)
                    except OSError:
                        continue
        return total

    def gc_blobs(self, live_oids: AbstractSet[str], dry_run: bool = False) -> BlobGcStats:
        if not os.path.isdir(self.blobs_dir) or os.path.islink(self.blobs_dir):
            return BlobGcStats(0, 0)
        deleted = 0
        reclaimed = 0
        for shard in sorted(os.listdir(self.blobs_dir)):
            shard_dir = os.path.join(self.blobs_dir, shard)
            if len(shard) != 2 or os.path.islink(shard_dir) or not os.path.isdir(shard_dir):
                continue
            for fname in sorted(os.listdir(shard_dir)):
                if not fname.endswith(".zlib"):
                    continue
                oid = shard + fname[:-5]
                if not _HEX64_RE.fullmatch(oid) or oid in live_oids:
                    continue
                fpath = os.path.join(shard_dir, fname)
                if os.path.islink(fpath):
                    continue
                try:
                    sz = os.path.getsize(fpath)
                    if not dry_run:
                        os.unlink(fpath)
                    deleted += 1
                    reclaimed += sz
                except OSError:
                    continue
            if not dry_run:
                try:
                    if not os.listdir(shard_dir):
                        os.rmdir(shard_dir)
                except OSError:
                    pass
        return BlobGcStats(deleted, reclaimed)


def read_substrate_text(
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    oid: str,
) -> str | None:
    """Return decoded UTF-8 text for ``oid``, or ``None`` if binary/uncached/unavailable."""
    if not oid or oid == NULL_OID:
        return ""
    if substrate is not None:
        if isinstance(substrate, _OptionalTextSubstrate):
            return substrate.read_text_opt(oid)
        return substrate.get_text(oid)
    if repo is None:
        return None
    try:
        return repo.get_blob(oid)
    except (GitError, OSError, UnicodeDecodeError) as exc:
        logger.debug("Failed to load blob %s: %s", oid, exc)
        return None


def render_substrate_delta(
    substrate: WorkspaceSubstrate | None,
    repo: Repo | None,
    old_oid: str,
    new_oid: str,
    target: str,
    diff_fn: Callable[[str, str, str], tuple[str, str]],
) -> tuple[str, str]:
    """Render a diff between ``old_oid`` and ``new_oid`` without fabricating text deletions."""
    old_absent = not old_oid or old_oid == NULL_OID
    new_absent = not new_oid or new_oid == NULL_OID
    if old_absent and new_absent:
        return "0 changed line(s)", ""
    if old_absent:
        new_text = read_substrate_text(substrate, repo, new_oid)
        if new_text is None:
            return f"binary or uncached file created ({new_oid[:12]})", ""
        if new_text == "":
            return "empty file created", ""
        return diff_fn("", new_text, target)
    if new_absent:
        old_text = read_substrate_text(substrate, repo, old_oid)
        if old_text is None:
            return f"binary or uncached file deleted ({old_oid[:12]})", ""
        if old_text == "":
            return "empty file deleted", ""
        return diff_fn(old_text, "", target)
    old_text = read_substrate_text(substrate, repo, old_oid)
    new_text = read_substrate_text(substrate, repo, new_oid)
    if old_text is None or new_text is None:
        return f"binary or uncached file updated ({old_oid[:12]} -> {new_oid[:12]})", ""
    return diff_fn(old_text, new_text, target)


# ------------------------------------------------------------------ Built-in Drivers & Registry
def _unscoped_stop_dirs() -> list[str]:
    user_home = os.path.realpath(os.path.expanduser("~"))
    sys_tmp = os.path.realpath(tempfile.gettempdir())
    candidates = [
        *_FORBIDDEN_ROOTS,
        "/tmp",
        "/private/tmp",
        user_home,
        os.path.dirname(user_home),
        sys_tmp,
    ]
    for env_key in ("APPDATA", "LOCALAPPDATA", "ProgramData"):
        env_val = os.environ.get(env_key)
        if env_val:
            candidates.append(os.path.realpath(env_val))
    return [c for c in candidates if c]


def _is_forbidden_subtree(real: str) -> bool:
    roots: list[str] = list(_FORBIDDEN_SUBTREES)
    if os.name == "nt":
        for env_key in ("SystemRoot", "WINDIR", "ProgramFiles", "ProgramFiles(x86)", "ProgramData"):
            env_val = os.environ.get(env_key)
            if env_val:
                roots.append(env_val)
    for bad in roots:
        bad_real = os.path.realpath(bad)
        for prefix in {bad, bad_real}:
            if same_or_subpath(real, prefix):
                return True
    return False


def _has_child_git_repo(dir_path: str) -> bool:
    try:
        with os.scandir(dir_path) as entries:
            for idx, entry in enumerate(entries):
                if idx >= 256:
                    break
                if entry.name in IGNORED_DIRS or entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False) and os.path.exists(
                    os.path.join(entry.path, ".git")
                ):
                    return True
    except OSError:
        return False
    return False


def _discover_fs_workspace(cwd: str) -> str | None:
    if is_uri_workspace(cwd):
        return None
    real = os.path.realpath(cwd)
    if os.path.isfile(real):
        real = os.path.dirname(real)
    if not os.path.isdir(real):
        return None
    if os.path.dirname(real) == real:
        return None
    parts = [p.lower() for p in real.replace("\\", "/").split("/") if p]
    if any(p in _NEVER_WORKSPACE_DIRS for p in parts):
        return None
    home = rtxn_home_dir()
    if (
        same_or_subpath(real, home)
        or any(same_path(real, r) for r in _FORBIDDEN_ROOTS)
        or _is_forbidden_subtree(real)
    ):
        return None

    stop_dirs = _unscoped_stop_dirs()
    chain: list[str] = []
    cur = real
    while True:
        if any(same_path(cur, s) for s in stop_dirs):
            break
        chain.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur or any(same_path(parent, s) for s in stop_dirs):
            break
        cur = parent

    if not chain:
        return None

    for anc in chain:
        if has_workspace_marker(anc):
            return anc

    for anc in reversed(chain):
        if not same_path(anc, real) and _has_child_git_repo(anc):
            continue
        st_root = fs_state_root_for(anc, home=home)
        if os.path.isfile(os.path.join(st_root, "txn.db")) or os.path.isfile(
            os.path.join(st_root, "store.url")
        ):
            return anc

    return real


@dataclass(frozen=True)
class GitSubstrateDriver:
    name: str = "git"
    priority: int = 100

    def probe(self, cwd: str) -> WorkspaceSubstrate | None:
        info = git_worktree_info(cwd)
        if info is None:
            return None
        top, common_git = info
        return GitSubstrate(
            workspace=top,
            state_root=os.path.join(common_git, "rtxn"),
            git_dir=common_git,
        )


@dataclass(frozen=True)
class FilesystemSubstrateDriver:
    name: str = "filesystem"
    priority: int = 10

    def probe(self, cwd: str) -> WorkspaceSubstrate | None:
        ws = _discover_fs_workspace(cwd)
        if ws is None:
            return None
        return FilesystemSubstrate(workspace=ws, state_root=fs_state_root_for(ws))


_REGISTRY_LOCK = threading.Lock()
_DRIVERS: tuple[SubstrateDriver, ...] = (GitSubstrateDriver(), FilesystemSubstrateDriver())


def register_substrate_driver(driver: SubstrateDriver) -> None:
    """Register or replace a ``SubstrateDriver`` sorted by descending ``priority``."""
    global _DRIVERS
    with _REGISTRY_LOCK:
        filtered = [d for d in _DRIVERS if d.name != driver.name]
        filtered.append(driver)
        filtered.sort(key=lambda d: d.priority, reverse=True)
        _DRIVERS = tuple(filtered)


def unregister_substrate_driver(name: str) -> bool:
    """Remove a registered ``SubstrateDriver`` by name."""
    global _DRIVERS
    with _REGISTRY_LOCK:
        before = len(_DRIVERS)
        _DRIVERS = tuple(d for d in _DRIVERS if d.name != name)
        return len(_DRIVERS) < before


def registered_substrate_drivers() -> tuple[SubstrateDriver, ...]:
    """Snapshot of currently registered drivers in probe order."""
    with _REGISTRY_LOCK:
        return _DRIVERS


def detect_substrate(cwd: str) -> WorkspaceSubstrate | None:
    """Select the highest-priority matching substrate for ``cwd`` (honors ``RTXN_SUBSTRATE``)."""
    drivers = registered_substrate_drivers()
    forced = (os.environ.get(SUBSTRATE_ENV) or "").strip()
    if forced:
        for drv in drivers:
            if drv.name == forced:
                return drv.probe(cwd)
        raise ValueError(f"Unknown {SUBSTRATE_ENV}={forced!r}")
    for drv in drivers:
        sub = drv.probe(cwd)
        if sub is not None:
            return sub
    return None
