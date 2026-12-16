"""
The sync lock file: '.git/hop-sync-lock'.

Written by every command that changes the origin when it takes the lock
(decorators.with_dynamic_branch_lock), deleted when it releases it. Left in
place when the command crashed, or when its .hop/ sync is incomplete: the
next command then refuses to run, and 'half_orm dev recover' completes the
sync.

Since #80 the file is JSON: the lock tag ('tag') and what tells who left it
('command', 'started' and, for an incomplete sync, 'left': a list of
{'branch', 'reason'}). Files written before hold the lock tag only.
"""

import json
import os
from typing import Optional


def path(base_dir: str) -> str:
    """Path of the sync lock file of the repository at `base_dir`."""
    return os.path.join(base_dir, '.git', 'hop-sync-lock')


def write(base_dir: str, info: dict) -> None:
    """Write the sync lock file. Best effort: an unwritable file only loses
    the information."""
    try:
        with open(path(base_dir), 'w') as f:
            json.dump(info, f, indent=2)
            f.write('\n')
    except OSError:
        pass


def read(base_dir: str) -> Optional[dict]:
    """The content of the sync lock file, or None if there is none.

    A file written before #80 (the lock tag only) is read as {'tag': <tag>}.
    Raises OSError if the file cannot be read.
    """
    lock_path = path(base_dir)
    if not os.path.exists(lock_path):
        return None
    with open(lock_path) as f:
        content = f.read().strip()
    if content.startswith('{'):
        try:
            info = json.loads(content)
            if isinstance(info, dict) and info.get('tag'):
                return info
        except ValueError:
            pass
    return {'tag': content}


def describe(info: dict) -> str:
    """What the sync lock file says, for a person."""
    command = info.get('command')
    started = info.get('started')
    left = info.get('left')
    if left:
        by = f"'{command}'" if command else 'a previous command'
        when = f" on {started}" if started else ''
        lines = [
            f"The .hop/ sync of {by}{when} is incomplete.",
            "The command itself was done; .hop/ was not pushed to:",
        ]
        lines += [f"  - {item['branch']}: {item.get('reason') or 'unknown reason'}"
                  for item in left]
        lines.append("Run 'half_orm dev recover' to complete the sync.")
        return '\n'.join(lines)
    if command:
        when = f" started on {started}" if started else ''
        return (
            f"'{command}'{when} did not finish (crash or interruption): "
            f"it still holds the sync lock ({info['tag']}).\n"
            "Run 'half_orm dev recover' to complete or clean up the interrupted operation."
        )
    return (
        "A previous sync operation was interrupted (crash or network failure).\n"
        "Run 'half_orm dev recover' to complete or clean up the interrupted operation."
    )
