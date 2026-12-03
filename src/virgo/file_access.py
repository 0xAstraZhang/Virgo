"""Application-level Broker file operations enforced by PermissionPolicy.

Guardrail model (no retained directory-handle TOCTOU chains, no hardlink scans):
- Broker resolves paths so approval dialogs show real paths and symlinks cannot
  escape read/write rules.
- Reads resolve and check the target, use O_NOFOLLOW when available, and verify S_ISREG.
- Writes/edits do not follow a target symlink, open existing files with
  O_NOFOLLOW, and commit via atomic temp-file replacement in the target's parent.
- Single-file grants work directly without requiring a parent-directory grant.
"""
from __future__ import annotations

import errno
import io
import os
import stat
import tempfile
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Literal

from ._gitignore import (
    MAX_GITIGNORE_BYTES,
    load_ancestor_scopes,
    matches_scopes,
    read_gitignore_rules,
)
from .execution_policy import PermissionPolicy, is_native_windows, lexical_path
from .execution_types import FileAccessDenied

MAX_WALK_FILES = 100_000
IGNORE_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".idea",
    "dist",
    "build",
}


def same_directory(left: Path, right: Path) -> bool:
    """Report whether two filesystem directories resolve to the same location."""
    try:
        return left.resolve() == right.resolve()
    except (OSError, RuntimeError):
        return False


def resolve_read_path(raw: str | Path, cwd: Path) -> Path:
    """Resolve a read/search path to its real filesystem location."""
    return lexical_path(raw, cwd).resolve()


def resolve_write_path(raw: str | Path, cwd: Path) -> Path:
    """Resolve ancestor symlinks while preserving the final path component."""
    lex = lexical_path(raw, cwd)
    if lex.parent == lex or not lex.name:
        return lex.resolve()
    return lex.parent.resolve() / lex.name


def check_read(path: Path, policy: PermissionPolicy) -> None:
    if policy.unrestricted:
        return
    if policy.denied(path, "read"):
        raise FileAccessDenied(
            f"Sandbox read denied for protected resource: {path}",
            dimension="protected_path", target=path,
        )
    if not policy.allows(path, "read"):
        raise FileAccessDenied(
            f"Sandbox read is outside the permitted filesystem scope: {path}",
            dimension="read_paths", target=path,
        )


def check_write(path: Path, policy: PermissionPolicy) -> None:
    if policy.unrestricted:
        return
    if policy.hard_denied(path):
        raise FileAccessDenied(
            f"Protected resource is not writable: {path}",
            dimension="protected_path", target=path,
        )
    if not policy.allows(path, "write"):
        reason = (
            f"Write confirmation required for control directory: {path}"
            if policy.denied(path, "write")
            else f"No write grant for {path}"
        )
        raise FileAccessDenied(
            reason,
            dimension="write_paths", target=path,
        )


@contextmanager
def open_read(path: Path, policy: PermissionPolicy, *, resolved_parent: bool = False):
    """Open one policy-checked regular file and return its stream and initial size."""
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags = (os.O_RDONLY | nofollow
             | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0))
    if resolved_parent and nofollow:
        # Caller guarantees ancestor directories are symlink-free. Attempt O_NOFOLLOW open
        # directly (avoiding ancestor lstat walks) and fall back to full resolve on ELOOP.
        check_read(path, policy)
        try:
            fd = os.open(path, flags)
            resolved = path
        except OSError as error:
            if error.errno != errno.ELOOP:
                if error.errno == errno.ENOTDIR:
                    raise FileAccessDenied(
                        f"Cannot open symbolic link or non-file target: {path}",
                        target=path,
                    ) from error
                raise
            resolved = path.resolve()
            check_read(resolved, policy)
            try:
                fd = os.open(resolved, flags)
            except OSError as inner:
                if inner.errno in {errno.ELOOP, errno.ENOTDIR}:
                    raise FileAccessDenied(
                        f"Cannot open symbolic link or non-file target: {resolved}",
                        target=resolved,
                    ) from inner
                raise
    else:
        resolved = path.resolve()
        check_read(resolved, policy)
        try:
            fd = os.open(resolved, flags)
        except OSError as error:
            if error.errno in {errno.ELOOP, errno.ENOTDIR}:
                raise FileAccessDenied(
                    f"Cannot open symbolic link or non-file target: {resolved}",
                    target=resolved,
                ) from error
            raise
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if stat.S_ISDIR(info.st_mode):
            raise IsADirectoryError(errno.EISDIR, "Is a directory", str(resolved))
        if not stat.S_ISREG(info.st_mode):
            raise FileAccessDenied(f"Read requires a regular file: {resolved}", target=resolved)
        yield stream, info.st_size


def read_bytes(path: Path, policy: PermissionPolicy, *,
               max_bytes: int | None = None, tail: bool = False,
               resolved_parent: bool = False) -> bytes | tuple[bytes, int] | None:
    with open_read(path, policy, resolved_parent=resolved_parent) as (stream, size):
        if not tail and max_bytes is not None and size > max_bytes:
            return None
        if tail:
            if max_bytes is None:
                data = stream.read()
            else:
                stream.seek(max(0, size - max_bytes))
                data = stream.read(max_bytes)
            return data, size
        return stream.read() if max_bytes is None else stream.read(max_bytes + 1)


def file_version(info: os.stat_result) -> tuple[int, ...]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def current_file_version(path: Path) -> tuple[int, ...]:
    """Sample the final entry without following it, for comparison with the source fd."""
    if not is_native_windows():
        return file_version(path.lstat())

    import msvcrt

    import ntsecuritycon
    import win32file

    from ._win32 import win32_call

    # Windows path stat and fstat can report different ctimes for the same file.
    # Use fstat at both ends, opening only for metadata and allowing other users to save.
    share = win32file.FILE_SHARE_READ | win32file.FILE_SHARE_WRITE | win32file.FILE_SHARE_DELETE
    flags = win32file.FILE_FLAG_OPEN_REPARSE_POINT | win32file.FILE_FLAG_BACKUP_SEMANTICS
    handle = win32_call(win32file.CreateFile, str(path), ntsecuritycon.FILE_READ_ATTRIBUTES,
                        share, None, win32file.OPEN_EXISTING, flags, None)
    with closing(handle):
        fd = msvcrt.open_osfhandle(int(handle), os.O_RDONLY)
        handle.Detach()  # The descriptor now owns the handle.
    try:
        return file_version(os.fstat(fd))
    finally:
        os.close(fd)


def _new_file_mode(staged: Path) -> int:
    if os.name != "posix":
        return 0o600  # Windows chmod only controls the read-only attribute.
    requested = 0o600 | (staged.parent.stat().st_mode & 0o064)
    # An empty sibling gets the filesystem's creation mode, including the umask.
    # Keep the payload private while staging and leave the process-wide umask alone.
    probe = staged.with_suffix(".mode")
    fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, requested)
    try:
        probe.unlink()
        return os.fstat(fd).st_mode & requested
    finally:
        os.close(fd)


@contextmanager
def open_mutation(path: Path, policy: PermissionPolicy, *, create: bool,
                  max_read_bytes: int | None = None):
    """Yield (stream, existed, commit) for an atomic, no-follow file mutation.

    For restricted policies, target symlinks are always rejected (never followed),
    and existing files are opened with O_NOFOLLOW. Atomic replacement via a
    temporary file in the target's parent directory also ensures hardlinked files
    never mutate external link targets and single-file grants work without a
    parent-directory grant.
    """
    target = path if path.parent == path or not path.name else path.parent.resolve() / path.name
    check_write(target, policy)

    # Reject target symlinks for restricted policies.
    if not policy.unrestricted:
        try:
            linfo = os.lstat(target)
        except FileNotFoundError:
            linfo = None
        else:
            if stat.S_ISLNK(linfo.st_mode):
                raise FileAccessDenied(
                    f"Refusing to modify symbolic link target: {target}",
                    dimension="protected_path", target=target,
                )

    existed = False
    existing_mode: int | None = None
    edit_version = None
    initial = b""

    open_flags = (os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
                  | (0 if policy.unrestricted else getattr(os, "O_NOFOLLOW", 0)))
    try:
        fd = os.open(target, open_flags)
    except FileNotFoundError:
        if not create:
            raise
    except OSError as error:
        if error.errno in {errno.ELOOP, errno.ENOTDIR} and not policy.unrestricted:
            raise FileAccessDenied(
                f"Refusing to modify symbolic link target: {target}",
                dimension="protected_path", target=target,
            ) from error
        raise
    else:
        with os.fdopen(fd, "rb") as source:
            info = os.fstat(source.fileno())
            if stat.S_ISDIR(info.st_mode):
                raise IsADirectoryError(errno.EISDIR, "Is a directory", str(target))
            if not stat.S_ISREG(info.st_mode):
                raise FileAccessDenied(f"File mutation requires a regular file: {target}", target=target)
            existed = True
            existing_mode = stat.S_IMODE(info.st_mode)
            if not create:
                edit_version = file_version(info)
                if max_read_bytes is not None and info.st_size > max_read_bytes:
                    raise ValueError(f"File exceeds maximum editable size ({max_read_bytes} bytes): {target}")
                initial = source.read() if max_read_bytes is None else source.read(info.st_size + 1)
                if max_read_bytes is not None and len(initial) > max_read_bytes:
                    raise ValueError(f"File exceeds maximum editable size ({max_read_bytes} bytes): {target}")
                if max_read_bytes is not None and len(initial) != info.st_size:
                    raise ValueError(f"File changed during edit: {target}. Read its current contents before retrying.")

    buffer = io.BytesIO(initial)

    def commit(*, exclusive=False):
        data = buffer.getvalue()
        if create:
            target.parent.mkdir(parents=True, exist_ok=True)
        # Re-check symlink immediately before replacement for restricted policies.
        if not policy.unrestricted:
            try:
                if stat.S_ISLNK(os.lstat(target).st_mode):
                    raise FileAccessDenied(
                        f"Refusing to modify symbolic link target: {target}",
                        dimension="protected_path", target=target,
                    )
            except FileNotFoundError:
                pass
        # For unrestricted Host mode editing an existing symlink, preserve legacy
        # host behavior by writing through to the symlink's resolved destination.
        destination = target.resolve() if (not exclusive and policy.unrestricted and target.is_symlink()) else target
        fd_tmp, tmp_name = tempfile.mkstemp(prefix=".virgo-tmp-", dir=destination.parent)
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd_tmp, "wb") as handle:
                handle.write(data)
                handle.flush()
            file_mode = existing_mode if existing_mode is not None else _new_file_mode(tmp_path)
            try:
                os.chmod(tmp_path, file_mode)
            except OSError:
                pass
            if exclusive:
                # Publishing a new name must not overwrite a concurrent creator.
                os.link(tmp_path, destination)
            else:
                if edit_version is not None:
                    try:
                        current = current_file_version(destination)
                    except FileNotFoundError:
                        current = None
                    if current != edit_version:
                        raise ValueError(f"File changed during edit: {target}. Read its current contents before retrying.")
                os.replace(tmp_path, destination)
                tmp_path = None
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    try:
        yield buffer, existed, commit
    finally:
        buffer.close()


def walk_files(path: Path, policy: PermissionPolicy, ignore: set[str], *,
               max_depth: int | None = None, max_files: int = MAX_WALK_FILES,
               respect_gitignore: bool = False, gitignore_root: Path | None = None,
               include_directories: bool = False, need_stat: bool | Literal["entry"] = True,
               dir_filter=None, signal=None, on_directory_error=None):
    """Yield a path and its stat, deferred directory entry, or None within read policy and entry budget.

    Uses ``os.scandir`` to avoid redundant ``lstat``/``realpath`` syscalls on
    regular files. Directory candidates are opt-in; existing Broker callers
    receive only files.
    """
    root_path = path.resolve()
    check_read(root_path, policy)
    if signal is not None and signal.is_set():
        return

    unrestricted = policy.unrestricted
    deny_roots = () if unrestricted else policy.deny_roots("read")

    def _has_descendant_deny(directory: Path) -> bool:
        return bool(deny_roots) and any(
            root != directory and root.is_relative_to(directory) for root in deny_roots
        )

    def _read_ignore(file_path: Path) -> bytes | None:
        return read_bytes(file_path, policy, max_bytes=MAX_GITIGNORE_BYTES, resolved_parent=True)

    base_scopes = []
    if respect_gitignore:
        def _can_descend(directory: Path) -> bool:
            if unrestricted:
                return True
            return not policy.denied(directory, "read") and policy.allows(directory, "read")

        base_scopes = load_ancestor_scopes(
            root_path, _read_ignore, can_descend=_can_descend, stop_root=gitignore_root
        )

    yielded = 0
    # Stack entries: (directory_path, rel_posix_prefix, depth, inherited_scopes, check_dir_denies)
    stack: list[tuple[Path, str, int, list, bool]] = [
        (root_path, "", 0, base_scopes, _has_descendant_deny(root_path))
    ]
    while stack:
        if signal is not None and signal.is_set():
            return
        current, rel_prefix, depth, scopes, check_denies = stack.pop()
        try:
            with os.scandir(current) as iterator:
                entries = list(iterator)
        except OSError as error:
            if on_directory_error is not None:
                on_directory_error(error)
            continue

        dir_entries = []
        file_entries = []
        has_local_gitignore = False
        for entry in entries:
            name = entry.name
            # A linked worktree's .git is a file. Other ignored names apply only to directories.
            if name == ".git" and name in ignore:
                continue
            try:
                is_symlink = entry.is_symlink() or (hasattr(entry, "is_junction") and entry.is_junction())
                if is_symlink:
                    # Match os.walk(followlinks=False): skip symlinked directories, keep symlinked/broken files.
                    if entry.is_dir(follow_symlinks=True):
                        continue
                    file_entries.append((name, entry, True))
                elif entry.is_dir(follow_symlinks=False):
                    dir_entries.append((name, entry))
                else:
                    if respect_gitignore and name == ".gitignore" and current != root_path:
                        has_local_gitignore = True
                    file_entries.append((name, entry, False))
            except OSError:
                continue

        if has_local_gitignore:
            local_rules = read_gitignore_rules(current / ".gitignore", _read_ignore)
            if local_rules:
                scopes = [*scopes, (current, local_rules)]

        dir_entries.sort(key=lambda item: item[0])
        file_entries.sort(key=lambda item: item[0])

        kept_dirs: list[tuple[Path, str, os.DirEntry, bool]] = []
        for name, entry in dir_entries:
            if name in ignore:
                continue
            child = Path(entry.path)
            child_rel = f"{rel_prefix}/{name}" if rel_prefix else name
            if not unrestricted:
                try:
                    # Directory discovery must not follow junctions or other
                    # aliases out of the explicit search root.
                    if include_directories and child.resolve() != child:
                        continue
                    if check_denies and policy.denied(child, "read"):
                        continue
                except (OSError, RuntimeError):
                    continue
            if respect_gitignore and scopes and matches_scopes(child, True, scopes):
                continue
            if dir_filter is not None and not dir_filter(child_rel):
                continue
            kept_dirs.append((child, child_rel, entry, check_denies and _has_descendant_deny(child)))

        if include_directories:
            for directory, _rel, entry, _sub_denies in kept_dirs:
                if yielded >= max_files:
                    return
                try:
                    info = entry if need_stat == "entry" else None
                    if need_stat is True:
                        info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                yielded += 1
                yield directory, info

        if max_depth is None or depth < max_depth - 1:
            for directory, child_rel, _entry, sub_denies in reversed(kept_dirs):
                stack.append((directory, child_rel, depth + 1, scopes, sub_denies))

        for idx, (_name, entry, is_symlink) in enumerate(file_entries):
            if yielded >= max_files:
                return
            if idx and idx % 256 == 0 and signal is not None and signal.is_set():
                return
            file = Path(entry.path)
            if respect_gitignore and scopes and matches_scopes(file, False, scopes):
                continue
            if not unrestricted:
                if is_symlink:
                    try:
                        resolved = file.resolve()
                    except OSError:
                        resolved = file
                    if policy.denied(resolved, "read"):
                        continue
                elif check_denies and policy.denied(file, "read"):
                    continue
            if need_stat == "entry":
                info = entry
            elif need_stat:
                try:
                    info = entry.stat(follow_symlinks=unrestricted)
                except OSError:
                    info = None
            else:
                info = None
            yielded += 1
            yield file, info
