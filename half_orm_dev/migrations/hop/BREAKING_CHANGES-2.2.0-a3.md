# half-orm-dev 2.2.0-a3 — Breaking Changes

## `set-git-origin` refuses an origin that holds something else

It used to overwrite the branches of the new origin, whatever they were. The
new origin must now be empty, or hold nothing but the project: the same
branches, up to date or behind. It must also be reachable, and your working
tree must have no uncommitted changes. Otherwise the command stops with exit
code 1, and nothing is changed.

The present origin must be reachable too. If it is gone for good,
`--without-old-origin` moves what your clone fetched from it last.

## After `set-git-origin`, the other clones stop until they change their origin

The old origin is told of the move. In every other clone, production and
staging servers included, the next command that reads it (`upgrade`, for
instance) stops and gives the command to run:

```
git remote set-url origin <new origin> && git fetch --prune
```

Before moving a project, install this version in every clone: with an
earlier one, a command can still write to the old origin after the move.
Plan the change of address of the production servers, which can no longer be
upgraded before it.
