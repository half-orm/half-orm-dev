# half-orm-dev 2.1.0-a1 — Breaking Changes

## `.hop/` is the branch `ho-state`

Until now, every branch tracked `.hop/` (`config`, `releases/`, `model/`),
and every command copied it to every active branch, with a "[HOP] Sync
.hop/" commit on each. From 2.1, the state of the project lives in one
branch, `ho-state`, with no common history with the code, and `.hop/` is
where it is checked out in each clone (a git worktree):

- the paths do not change: `.hop/config`, `.hop/releases/0.1.0-patches.toml`,
  `.hop/model/schema.sql` are where they were, and your local files
  (`.hop/local_config`, `.hop/alt_config`, `.hop/backups/`) stay;
- the code branches no longer track `.hop/` (their `.gitignore` has
  `/.hop/`): `git log ho-prod` shows the releases, `git log` on a patch
  branch your work, without the sync commits;
- each command that changes the state makes one commit on `ho-state`:
  `git -C .hop log` is the journal of the project (`release create 0.2.0`,
  `patch merge 3-comments`...);
- `git switch ho-state` is refused by git (the branch is checked out at
  `.hop/`), and the pre-commit hook refuses a commit on it: only
  half_orm dev writes it. Protecting `ho-state` on your forge as well is a
  good idea;
- half-orm-dev writes nothing on a patch branch after creating it:
  `patch merge` no longer copies `Patches/staged/<id>` to the other
  branches, and `patch apply` reads the merged patches of its release on
  the release branch. A developer pushing on their patch branch no longer
  makes another developer's command fail;
- `patch merge` publishes the release branch and `ho-state` in one atomic
  push, like `release create`.

`half_orm dev migrate`, run once on a clean clone, does it all in one
push: it creates `ho-state` from the `.hop/` of `ho-prod`, removes `.hop/`
from every branch that tracks it (`ho-prod`, `ho-release/*`, `ho-patch/*`,
`ho-staged/*`, `ho-detached/*`) and checks `ho-state` out at `.hop/`. In
that clone, a branch with commits not pushed yet keeps them: it becomes a
merge of what it was, without `.hop/`, and of the migrated branch, so its
next push goes through.

The other clones follow at their first command: half_orm dev moves their
`ho-*` branches to the migrated ones when it can, and checks `ho-state`
out at `.hop/`. A patch branch with work not pushed yet keeps it; `.hop/`
is only taken out of its index: commit that ("stop tracking .hop/"), then
`git pull`.

Do not check out a commit of before the migration (an old tag) in the
clone of the project: it tracks `.hop/`, which is ho-state's now; git
refuses. Use another clone, or `git worktree add`, to look at one.

A plain `git clone` has no `.hop/`: the first half_orm dev command checks
`ho-state` out. `half_orm dev clone` does it at once, on production and
staging servers too.

An older version of half_orm dev does not work on a migrated repository
(its `hop_version` is 2.1.0-a1): on a development machine it installs
2.1.0-a1 and starts again; on a server it stops and says to install it.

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

`release create` publishes the new release branch and the new release
file (one commit on `ho-state`) in that one push. If someone publishes
`ho-state` while it runs, nothing is published and nothing changes in
your clone: the command says someone pushed in between; run it again. It
no longer leaves a release file announcing a release whose branch was not
pushed. The other commands follow in the next versions.

The commits of half-orm-dev are built with `git commit-tree`, which runs
no hook. They are signed if `git commit` would sign them
(`commit.gpgSign`).
