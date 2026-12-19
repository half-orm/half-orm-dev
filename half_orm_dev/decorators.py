"""
Decorators for half-orm-dev.

Provides common decorators for ReleaseManager and PatchManager.
"""

import os
import signal
import sys
from functools import wraps


def _command_line(func) -> str:
    """The command as typed ('half_orm dev patch merge'), or the method name
    when not run from the command line."""
    argv = sys.argv
    if argv and os.path.basename(argv[0]) == 'half_orm':
        return ' '.join(['half_orm'] + argv[1:])
    return func.__name__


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
            # Support both Manager classes (self._repo) and Repo itself (self)
            repo = getattr(self, '_repo', self)
            lock_tag = None
            locked_branch = None
            try:
                # Without reaching the origin: no interrupted sync, no
                # uncommitted change.
                repo.check_ready_to_change_origin()
                repo.drop_leftover_recovery_refs()

                # Determine branch name dynamically
                locked_branch = branch_getter(self, *args, **kwargs)

                # Acquire lock
                lock_tag = repo.hgit.acquire_branch_lock(locked_branch, timeout_minutes=timeout_minutes)

                # Under the lock, so that nobody pushes in between: every
                # ho-* branch up to date with the origin (#70).
                repo.sync_with_origin()

                # Execute the method
                result = func(self, *args, **kwargs)

                # After success, sync .hop/ from current branch to all other active branches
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
                    for error in sync_result.get('errors') or []:
                        print(f"Warning: .hop/ sync error: {error}", file=sys.stderr)
                except Exception as e:
                    print(f"Warning: Failed to sync .hop/ to active branches: {e}", file=sys.stderr)

                return result
            finally:
                if lock_tag:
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

        return wrapper
    return decorator
