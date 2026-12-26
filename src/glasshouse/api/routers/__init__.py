"""HTTP routers for the needle's read surface.

Each router takes the engine or the commit client through the
`Annotated` dependency aliases in `api.deps`; the app factory includes
them. Reads go through the generated views (law 4); `/explain` is a
read-only dry run through the commit layer.
"""
