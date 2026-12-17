# half-orm-dev 2.0.0-a11 — Breaking Changes

2.0.0-a10 is yanked from PyPI, like 2.0.0-a9. The breaking changes of
2.0.0-a9 and 2.0.0-a10 (above, if you migrate from an older version) stand,
except for the one changed here.

## A generated file changed by hand no longer stops the generation

The generated tests `tests/<schema>/<table>/test_<schema>_<table>.py` and
`tests/conftest.py` carry a fingerprint. With 2.0.0-a9 and 2.0.0-a10, one
changed by hand stopped the generation: `patch apply` failed and, with
2.0.0-a10, `half_orm dev migrate` exited with 1. A project whose
`tests/conftest.py` had been customised was blocked at its first command,
the migration included, although its tests still ran.

Now, as dpkg does with a configuration file changed by its administrator,
such a file is left as it is, and the version half-orm-dev writes goes next
to it, as `<file>.honew` (for instance `tests/conftest.py.honew`). The
`.honew` files are excluded from Git in your clone (`.git/info/exclude`) and
never committed. `patch apply`, `migrate` and `check` list them; **`patch
merge` refuses the patch while there are any**, since the tests of a release
must run with the files half-orm-dev writes.

For each file listed: move what you added to another file (fixtures to
`tests/custom_conftest.py`, which `tests/conftest.py` imports, or to a
`conftest.py` of a subdirectory; tests to another file of the same
directory), then replace the file with its `.honew`:

    diff tests/conftest.py tests/conftest.py.honew
    mv tests/conftest.py.honew tests/conftest.py

The next `patch apply` removes the `.honew` files that have no reason to be
any more.
