# Bootstrap data

`bootstrap/` holds the scripts that fill a new instance of the database with
what is specific to it: an initial admin account, a per-site secret, local
settings.

```
bootstrap/
├── 01-site-settings.sql
└── 02-owner.py
```

They run **once**, at `half_orm dev clone`, after the database has been
restored from the production schema, in the alphabetical order of their
names. `.sql` files are run on the open connection.

A `.py` file can define `run(model)`: it is then called with the halfORM model
of the project, on the open connection. The project root is on the Python
path, so the generated package can be imported:

```python
from blog.blog.author import Author


def run(model):
    """The owner of this blog: each instance has its own."""
    Author(name='owner').ho_insert()
```

A file without `run(model)` is run as a script. When the project has a
`requirements.txt`, every Python file is run with the interpreter of the
project's `.venv` (`run(model)` then receives a model connected to the same
database).

## Reference data belongs in patches

Data every instance must have (a system role, a list of countries) is not
bootstrap data: write it as idempotent DML in a **patch**. It then reaches
existing databases through `upgrade`, and once released it is part of
`data-X.Y.Z.sql`, which `patch apply` and `clone` restore. Bootstrap scripts
never are: they do not run again on `patch apply`, `patch merge` or
`release promote`, and a script that is not idempotent would corrupt a
database if it ran twice.
