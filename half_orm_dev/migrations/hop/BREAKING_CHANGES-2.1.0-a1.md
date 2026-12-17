# half-orm-dev 2.1.0-a1 — Breaking Changes

## Git 2.38 or later

half-orm-dev now needs Git 2.38 or later (October 2022; Debian 12 ships
2.39) on every machine that runs a command changing the origin. A command
builds its commits without touching your working tree, then publishes them
in one atomic push, each branch checked against the state the command
started from (`git push --atomic --force-with-lease`). With an older Git,
the command stops before changing anything and says so: upgrade Git
(`git --version` to check). Production and staging servers, which never
push, are not concerned.

## `release create`: all or nothing

`release create` publishes `ho-prod` with the new release file, the new
release branch and the `.hop/` sync of every active branch in that one
push. If another developer pushes on one of these branches while it runs
(their patch branch, for instance), nothing is published and nothing
changes in your clone: the command says someone pushed in between; run it
again. It no longer leaves `ho-prod` announcing a release whose branch was
not pushed. The other commands follow in the next versions.

The commits of `release create` are built with `git commit-tree`, which
runs no hook: the pre-commit hook that keeps developers from committing on
`ho-prod` does not apply to half-orm-dev's own commits. They are signed if
`git commit` would sign them (`commit.gpgSign`).
