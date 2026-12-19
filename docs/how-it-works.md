# How it works

What half-orm-dev does behind the commands. None of it is needed to develop
a project: read it when you meet one of these names in `git branch -a`,
`git log` or a message, or when something went wrong.

## Glossary

| Name | What it is |
|---|---|
| `ho-prod` | Production history: what is released, and the [quick-fixes](guides/hotfix.md#quick-fix-a-change-production-does-not-run). Only half-orm-dev commits there. |
| `ho-release/X.Y.Z` | Integration branch of a release (or of a [hotfix](guides/hotfix.md) of production X.Y.Z). Deleted at `release promote prod` (or `hotfix`). |
| `ho-patch/<id>` | A patch being developed: your branch. |
| `ho-staged/<id>` | A patch branch once merged, kept for reference until the release reaches production. |
| `ho-detached/<id>` | A [detached patch](guides/detached-patches.md), frozen until it is attached again. |
| `ho-prod-X.Y.Z` | The state of production version X.Y.Z (or `X.Y.Z.postN`), for `upgrade` and `rollback`. The three latest are kept. |
| `ho-state` | The state of the project, checked out at `.hop/` (see below). |
| `ho-validate/<id>`, `ho-validate/release-X.Y.Z`, `ho-promote/X.Y.Z-<target>` | Temporary branches of `patch merge`, `release apply` and `release promote`, deleted at the end. |
| tag `ho-patch/<number>` | The reservation of a patch number. |
| tag `lock-<branch>-<timestamp>` | A lock held by a running command. |
| tags `vX.Y.Z`, `vX.Y.Z-rcN` | A production version, a release candidate. |

```
ho-prod
├── ho-release/1.3.6
│   ├── ho-patch/12-fix-index
│   └── ho-staged/11-add-email        (merged)
└── ho-release/1.4.0
    └── ho-patch/15-orders

ho-detached/14-later                  (detached, waiting)
ho-prod-1.3.4  ho-prod-1.3.5          (production versions)

ho-state                              (the state of the project, checked out at .hop/)
```

## The state of the project: `.hop/`

`.hop/` holds the configuration of the project (`config`), the content of
every release (`releases/`) and the schema and data of each production
version (`model/`). It is not part of the code branches: it is the branch
`ho-state`, which has no common history with them, checked out at `.hop/` in
each clone (a git worktree). The code branches ignore `/.hop/`.

- Only half-orm-dev writes it: each command that changes the state (a patch
  created or merged, a promotion, a migration) makes one commit on
  `ho-state`. `git -C .hop log` is therefore the journal of the project.
- `git switch ho-state` is refused by git ("already used by worktree"), and
  the commit hook refuses a commit on it. Protecting `ho-state` on your forge
  too is a good idea.
- A plain `git clone` has no `.hop/`: the first half_orm dev command checks
  it out; `half_orm dev clone` does it at once.
- Your local files stay in `.hop/`, ignored by `ho-state`: `local_config`,
  `alt_config`, `production`, `staging`, `backups/`.
- Do not check out a commit of before 2.1 (an old tag) in the clone of the
  project: it tracks `.hop/`, and git refuses. Use another clone, or
  `git worktree add`.

### Release files

`.hop/releases/` records the content of every release:

```
.hop/releases/
├── 1.3.5.txt              # production 1.3.5: its patches, in order (immutable)
├── 1.3.5.post1.txt        # hotfix 1 of 1.3.5 (immutable)
├── 1.3.6-rc1.txt          # release candidate 1 of 1.3.6 (immutable)
├── 1.3.6-patches.toml     # 1.3.6 in preparation: its patches and their state
└── 1.4.0-patches.toml     # 1.4.0 in preparation
```

```toml
# .hop/releases/1.3.6-patches.toml
[patches]
"11-add-email" = { status = "staged", merge_commit = "3f2a9c1e" }
"12-fix-index" = { status = "candidate" }
```

The order of the patches is their order of application. A staged patch
records the commit that merged it into the release: its Python files are run
with the code of that commit. The `.txt` files list one patch per line
(`X.Y.Z-rcN.txt` adds the merge commit: `11-add-email:3f2a9c1e`). At
`release promote prod`, the TOML file is replaced by `X.Y.Z.txt`; at
`release promote hotfix`, by `X.Y.Z.postN.txt`.

### Where the patches are

| State | Recorded in | Directory | Branch |
|---|---|---|---|
| candidate | `X.Y.Z-patches.toml` | `Patches/<id>/` (on the patch branch) | `ho-patch/<id>` |
| staged | `X.Y.Z-patches.toml` | `Patches/staged/<id>/` (on the release branch) | `ho-staged/<id>` |
| detached | nowhere | `Patches/detached/<id>/` | `ho-detached/<id>` |
| released | `X.Y.Z.txt` | `Patches/staged/<id>/` (on `ho-prod`) | none |

`patch apply` on a patch branch reads the patches already merged into its
release on the release branch: half-orm-dev never writes on a patch branch
after creating it, so pushing yours is never in the way of another
developer's command.

### The shape of the history

`patch merge` always makes a merge commit, even where Git could
fast-forward: each staged patch is one merge on the first-parent line of
its release branch, with the patch's own commits on its second parent, and
that merge is its `merge_commit`. A promotion merges the release into
`ho-prod` the same way. The history reads level by level, without anything
rewritten:

```bash
git log --first-parent ho-prod                # one merge per release
git log --first-parent ho-release/1.4.0       # one merge per staged patch
git log --first-parent <merge of a release>^2 # the patches of that release
```

The merge of a patch is also where its release was just before it (its
first parent): what an un-staging goes back to. (A patch staged by a
fast-forward, before half-orm-dev 2.1, is found from its first commit.)

## Working with the origin

All developers share the origin repository recorded in `.hop/config`
(`git_origin`).

- **Patch numbers** are reserved there by pushing a tag `ho-patch/<number>`:
  two developers cannot take the same number.
- **Locks**: a command that changes a shared branch (`ho-prod`, a release
  branch) first pushes a tag `lock-<branch>-<timestamp>`, and removes it at
  the end. A lock older than its timeout (30 minutes by default) is
  considered stale and removed.
- **Up to date before changing anything**: such a command refuses to run
  with uncommitted changes. Once it holds the lock, it fetches the origin and
  brings every local `ho-*` branch up to date with it (creating those you do
  not have yet). It stops only on what needs you: a shared branch with
  commits that are not on the origin, a branch that has diverged, or an
  origin it cannot reach.
- **All or nothing** (`patch create`, `patch merge`, `patch detach`,
  `patch unstage`, `release create`, `release hotfix` and
  `release attach-patch`, the other commands to follow): the command builds its commits without touching your working
  tree, then publishes them in one atomic push, each branch checked against
  the state the command started from. If someone pushed on one of them in
  between, nothing is published, and the command says so: run it again.
  This needs Git 2.38 or later. The other commands still push branch by
  branch; if one stops half-way, `half_orm dev recover` finishes or cleans
  up (see [Troubleshooting](troubleshooting.md#shared-branches)).

A clone whose `origin` is another repository is a *mirror*: it can apply
patches but pushes nothing. See [Git origin and mirrors](guides/git-origin.md).

## Git hooks

`init`, `clone` and `check` install hooks in `.git/hooks/`:

- `pre-commit` refuses commits on `ho-prod` and `ho-state` (only half-orm-dev
  commits there), on `ho-detached/*`, and on a `ho-*` branch deleted from the
  origin. It also shows the undefined names of the staged Python files,
  without blocking.
- `prepare-commit-msg` appends the patch number to commit messages on
  `ho-patch/*`.
- On a production or staging server, `pre-commit`, `pre-push` and
  `reference-transaction` refuse commits, pushes and tags: the server only
  follows the origin.
