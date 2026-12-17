"""
Migration 2.0.0a9 — AGENTS.md and CLAUDE.md for existing projects (#86)

`init` writes them in new projects since 2.0.0-a9: AGENTS.md, the
instructions coding assistants read (how the project is developed, and the
halfORM good practices), and CLAUDE.md, which imports it. This migration
writes them on ho-prod when they are missing; the sync of the migration
brings them to the active branches. A file that exists is left untouched:
both belong to the project.
"""


def get_description():
    return "add AGENTS.md and CLAUDE.md, the instructions for coding assistants (#86)"


def migrate(repo):
    written = repo._write_agent_instructions()  # pylint: disable=protected-access
    for name in written:
        repo.hgit.add(name)
        print(f"  ✓ {name} added")
    return {'sync_files': written}
