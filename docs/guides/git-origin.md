# Git origin and mirrors

The origin repository is recorded in `.hop/config` (`git_origin`) at `init`.
half-orm-dev pushes to it, reserves patch numbers and takes its locks there.

## Working locally, without a Git server

The origin can be a bare repository on the same disk: half-orm-dev keeps its
patch number reservations and branch locks there, as it would on a server.

```bash
git init --bare ~/repos/myproject.git
half_orm dev init myproject --git-origin ~/repos/myproject.git
```

This is how half-orm-dev's own end-to-end tests run. Keep in mind that the
bare repository is then your only copy besides the working tree: back it up.

## Changing the origin

To move the project to a server, push it there, then:

```bash
half_orm dev set-git-origin git@github.com:user/myproject.git
```

`set-git-origin` updates `.hop/config`, the `Homepage` of `pyproject.toml`
and the Git remote, and syncs every active branch. A local origin gives
`pyproject.toml` no `Homepage` (setuptools only accepts a URL);
`set-git-origin` adds it.

## Mirrors

A clone whose own `origin` is not the `git_origin` of `.hop/config` is a
*mirror*: for instance a `git clone` of a colleague's working tree, to apply
their patch on another machine. A mirror runs `patch apply`, `check` and
`restore`, and its `ho-patch/*` branch can be committed to with git, but
half-orm-dev pushes nothing from it: reserving a patch number, merging,
releasing and migrating are refused there, with a message naming both
repositories.

The same repository written another way (SSH or HTTPS, with or without
`.git`, path or `file://`) is still the reference.
