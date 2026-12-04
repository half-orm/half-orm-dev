# half-orm-dev 2.0.0-a7 — Breaking Changes

## Generated modules no longer import MODEL

The modules generated for each relation started with

    from <package> import MODEL, ho_baseclasses

and now with

    from <package> import ho_baseclasses

`MODEL` was not used by the generated code. Your code between the
`PLACE YOUR CODE` marks may have used it through that import: once
`patch apply` regenerates the module, it raises `NameError: name 'MODEL'
is not defined`. The tests of the project find it.

**What to write instead:** in a method of the relation's class, use the
model of the class, `self.ho_model` (half-orm 2.2.0); for instance
`self.ho_model.execute_function('blog.get_trending_posts', days)`.
Code that belongs to no relation goes in a module of its own, which
imports `MODEL` itself (`from <package> import MODEL`). See "Your code" in
the Concepts page of the documentation:
https://half-orm.github.io/half-orm-dev/latest/concepts/#your-code

## half-orm 2.2.0 or later

half-orm-dev now requires half-orm 2.2.0, which provides `ho_model`.
