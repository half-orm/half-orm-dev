"""
compat(2.1.0a3, #94): the file '.git/hop-sync-lock'.

Until 2.1.0-a2, a command that pushed branch by branch left it behind when
it was interrupted, and 'half_orm dev recover' finished its pushes. Since
2.1.0-a3 a command publishes everything in one atomic push: nothing writes
this file, there is nothing to recover. One left by an earlier version still
stops every command that changes the origin, a migration included: some of
its branches may not be published.
"""

import json
import os
from typing import Optional


def path(base_dir: str) -> str:
    """Path of the sync lock file of the repository at `base_dir`."""
    return os.path.join(base_dir, '.git', 'hop-sync-lock')


def read(base_dir: str) -> Optional[dict]:
    """The content of the sync lock file, or None if there is none: 'tag',
    and since #80 'command' and 'started'."""
    try:
        with open(path(base_dir), encoding='utf-8') as file_:
            content = file_.read().strip()
    except FileNotFoundError:
        return None
    except OSError:
        return {'tag': '?'}
    if content.startswith('{'):
        try:
            info = json.loads(content)
            if isinstance(info, dict) and info.get('tag'):
                return info
        except ValueError:
            pass
    return {'tag': content}


def describe(info: dict, repo_version: Optional[str]) -> str:
    """What to do about the sync lock file.

    Args:
        repo_version: the version of the repository when it is not migrated
            yet (its half_orm_dev can finish the sync), None once it is.
    """
    command = f"'{info['command']}'" if info.get('command') else 'a previous command'
    when = f", started on {info['started']}," if info.get('started') else ''
    said = (f"{command}{when} was interrupted by a crash or a network failure, with an "
            f"earlier half_orm_dev: some of its branches may not be published "
            f"(lock: {info['tag']}). Nothing was changed.\n")
    if repo_version:
        return said + (
            f"Finish it with the version it ran with, then upgrade again:\n"
            f"  pip install half-orm-dev=={repo_version}\n"
            f"  half_orm dev recover")
    return said + (
        "The repository was migrated since, from another clone. Put your ho-* branches "
        "back on the origin if they differ (git branch -vv shows those ahead or behind), "
        "then remove the file:\n"
        "  git fetch --prune\n"
        "  git checkout <branch> && git reset --hard origin/<branch>\n"
        "  rm .git/hop-sync-lock")
