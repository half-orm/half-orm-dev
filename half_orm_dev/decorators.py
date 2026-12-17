"""
Decorators for half-orm-dev.

Provides common decorators for ReleaseManager and PatchManager.
"""

import os
import signal
import sys
import inspect
from datetime import datetime
from functools import wraps

from git.exc import GitCommandError

from half_orm_dev import sync_lock


def _has_recovery_refs(repo) -> bool:
    """Return True if refs/hop/sync/before/* exist (Phase 2 incomplete for some branch)."""
    try:
        refs = repo.hgit._HGit__git_repo.git.for_each_ref('refs/hop/sync/before/')
        return bool(refs.strip())
    except GitCommandError:
        return False


# The .hop/ sync a command left incomplete (#80): set by
# with_dynamic_branch_lock, read by the CLI once the command is done, to end
# with a message and a non-zero exit code.
_incomplete_sync = None


def pop_incomplete_sync():
    """Return, and forget, the sync lock information of the last command whose
    .hop/ sync was left incomplete (None if there is none)."""
    global _incomplete_sync
    info, _incomplete_sync = _incomplete_sync, None
    return info


def _command_line(func) -> str:
    """The command as typed ('half_orm dev patch merge'), or the method name
    when not run from the command line."""
    argv = sys.argv
    if argv and os.path.basename(argv[0]) == 'half_orm':
        return ' '.join(['half_orm'] + argv[1:])
    return func.__name__


def _branches_left(repo, errors) -> list:
    """The branches whose recovery ref is still there, each with the sync
    error that names it."""
    try:
        refs = repo.hgit._HGit__git_repo.git.for_each_ref(
            '--format=%(refname)', 'refs/hop/sync/before/')
    except GitCommandError:
        return []
    if not isinstance(refs, str):
        return []
    left = []
    for refname in refs.splitlines():
        if not refname.strip():
            continue
        branch = refname.strip()[len('refs/hop/sync/before/'):]
        reason = next(
            (str(e)[len(branch) + 2:] for e in errors
             if str(e).startswith(f'{branch}: ')),
            None)
        left.append({'branch': branch, 'reason': reason})
    return left


def with_dynamic_branch_lock(branch_getter, timeout_minutes: int = 30, sync_hop: bool = True):
    """
    Decorator to protect methods with a dynamic branch lock.

    Before the method, under the lock, brings every ho-* branch up to date
    with the origin (Repo.sync_with_origin, #70). After it, syncs the .hop/
    directory to all other active branches (from the current branch).

    Args:
        branch_getter: Callable that takes (self, *args, **kwargs) and returns branch name
        timeout_minutes: Lock timeout in minutes (default: 30)
        sync_hop: sync .hop/ after the method. False for a method that
            publishes its .hop/ sync itself, in its atomic push (#87).

    Usage:
        def _get_release_branch(self, patch_id, *args, **kwargs):
            # Logic to determine release branch from patch_id
            return f"ho-release/{version}"

        @with_dynamic_branch_lock(_get_release_branch)
        def merge_patch(self, patch_id):
            # Will lock the release branch determined by _get_release_branch
            ...

    Notes:
        - branch_getter is called with the same arguments as the decorated function
        - The lock is ALWAYS released in the finally block, even on error
        - After success, .hop/ is automatically synced from locked branch to all others
    """
    def decorator(func):
        @wraps(func)
        def wrapper(self, *args, **kwargs):
            global _incomplete_sync
            # Support both Manager classes (self._repo) and Repo itself (self)
            repo = getattr(self, '_repo', self)
            lock_tag = None
            locked_branch = None
            # Set to True when Phase 2 pushed some but not all branches.
            # In that case the lock and lock file must survive so 'hop recover'
            # can complete the work.
            _keep_lock_for_recovery = False
            try:
                # Without reaching the origin: no interrupted sync, no
                # uncommitted change.
                repo.check_ready_to_change_origin()
                # No sync pending: recovery refs still there were left by
                # earlier commands and would keep the lock of this one (#81).
                repo.drop_leftover_recovery_refs()

                # Determine branch name dynamically
                locked_branch = branch_getter(self, *args, **kwargs)

                # Acquire lock
                lock_tag = repo.hgit.acquire_branch_lock(locked_branch, timeout_minutes=timeout_minutes)

                # Write lock file so 'hop recover' can identify ownership
                # after a crash, and the next command say who left it (#80).
                lock_info = {
                    'tag': lock_tag,
                    'command': _command_line(func),
                    'started': datetime.now().strftime('%Y-%m-%d %H:%M'),
                }
                sync_lock.write(repo.base_dir, lock_info)

                # Under the lock, so that nobody pushes in between: every
                # ho-* branch up to date with the origin (#70).
                repo.sync_with_origin()

                # Execute the method
                result = func(self, *args, **kwargs)

                # After success, sync .hop/ from current branch to all other active branches
                sync_errors = []
                if not sync_hop:
                    return result
                if repo.state_is_shared:
                    # 2.1 (#92): .hop/ is ho-state; what the method changed in
                    # it and did not publish yet is published now.
                    repo.hop_state.publish(_command_line(func))
                    return result
                try:
                    sync_result = repo.sync_hop_to_active_branches(
                        reason=f"{func.__name__}"
                    )
                    sync_errors = sync_result.get('errors') or []
                    if sync_errors:
                        for error in sync_errors:
                            print(f"Warning: .hop/ sync error: {error}", file=sys.stderr)
                        # Recovery refs remaining means Phase 2 is incomplete
                        _keep_lock_for_recovery = _has_recovery_refs(repo)
                except Exception as e:
                    print(f"Warning: Failed to sync .hop/ to active branches: {e}", file=sys.stderr)
                    sync_errors = [str(e)]
                    _keep_lock_for_recovery = _has_recovery_refs(repo)

                if _keep_lock_for_recovery:
                    # The lock file says what is left, for the next command
                    # and for the CLI, which ends this one in error (#80).
                    lock_info['left'] = _branches_left(repo, sync_errors)
                    sync_lock.write(repo.base_dir, lock_info)
                    _incomplete_sync = lock_info

                return result
            finally:
                if lock_tag and not _keep_lock_for_recovery:
                    # Normal completion or pre-sync failure: release lock and clean up.
                    # Block SIGINT to prevent Ctrl+C from leaving an orphan lock tag.
                    interrupted = False
                    original_handler = signal.getsignal(signal.SIGINT)
                    signal.signal(signal.SIGINT, lambda s, f: setattr(
                        wrapper, '_interrupted', True) or None)
                    wrapper._interrupted = False
                    try:
                        repo.hgit.release_branch_lock(lock_tag)
                    finally:
                        interrupted = wrapper._interrupted
                        signal.signal(signal.SIGINT, original_handler)
                    if interrupted:
                        raise KeyboardInterrupt()

                    try:
                        os.unlink(sync_lock.path(repo.base_dir))
                    except FileNotFoundError:
                        pass

        return wrapper
    return decorator

class Node:
    def __init__(self, name):
        self.name = name
        self.children = []

class Node:
    def __init__(self, name):
        self.name = name
        self.children = []

def print_tree(node, depth=0):
    print("  " * depth + node.name)
    for child in node.children:
        print_tree(child, depth + 1)


def trace_package(package_root: str):
    def decorator(func):

        def wrapper(*args, **kwargs):
            root = Node(func.__qualname__)
            stack = [root]

            def tracer(frame, event, arg):
                filename = frame.f_code.co_filename

                # On garde uniquement les appels venant du package
                if package_root not in filename:
                    return tracer

                if event == 'call':
                    name = frame.f_code.co_qualname
                    node = Node(name)
                    stack[-1].children.append(node)
                    stack.append(node)

                elif event == 'return':
                    if len(stack) > 1:
                        stack.pop()

                return tracer

            sys.settrace(tracer)
            try:
                result = func(*args, **kwargs)
            finally:
                sys.settrace(None)

                print("\n=== Arbre d'exécution ===")
                print_tree(root)
                print("=========================\n")

            return result   # 🔥 retour normal, aucune modification

        return wrapper
    return decorator