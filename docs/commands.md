# Commands

Every command of `half_orm dev`, generated from its `--help`.

Which commands are offered depends on where you are: outside a project,
only `init` and `clone`; on a production server, `upgrade` and `rollback`;
in a [mirror](guides/git-origin.md#mirrors), `patch apply`, `check` and
`restore`; when the repository needs a migration, `migrate`. `half_orm dev`
alone lists the commands available in the current directory.

::: mkdocs-click
    :module: half_orm_dev.cli.reference
    :command: dev
    :prog_name: half_orm dev
    :depth: 1
    :list_subcommands: true
