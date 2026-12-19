"""
Where the data goes in a schema snapshot.

schema-X.Y.Z.sql is a `pg_dump --schema-only`: the tables and the functions,
then the indexes, constraints and triggers. pg_dump itself loads the data in
between. Loaded after the whole schema, the rows fire the triggers and are
checked against the foreign keys one table at a time: the database is not the
published one, or cannot be restored.
"""

import re
from typing import Tuple

# The types of pg_dump's "post-data" section.
POST_DATA_TYPES = frozenset({
    'CHECK CONSTRAINT', 'CONSTRAINT', 'EVENT TRIGGER', 'FK CONSTRAINT', 'INDEX',
    'INDEX ATTACH', 'MATERIALIZED VIEW DATA', 'POLICY', 'PUBLICATION',
    'PUBLICATION TABLE', 'PUBLICATION TABLES IN SCHEMA', 'ROW SECURITY', 'RULE',
    'STATISTICS', 'SUBSCRIPTION', 'TRIGGER',
})

# What pg_dump writes above each object, between two lines "--".
_HEADER = re.compile(r'-- Name: .*; Type: ([A-Z ]+); Schema: .*; Owner: .*')

# What may hold text that looks like a header (strings, function bodies,
# quoted names), read as a whole so that nothing is searched inside; and the
# unquoted names, where a $ does not open a string.
_TOKEN = re.compile(
    r"""
      --[^\n]*
    | /\*.*?\*/
    | \b[eE]'(?:[^'\\]|\\.|'')*'
    | '[^']*(?:''[^']*)*'
    | "[^"]*(?:""[^"]*)*"
    | \$(?P<tag>(?:[^\W\d]\w*)?)\$.*?\$(?P=tag)\$
    | [^\W\d][\w$]*
    """,
    re.VERBOSE | re.DOTALL)

# The materialized views are created empty: pg_dump fills them after the data.
# In their order of creation, which is the order of their dependencies.
REFRESH_MATERIALIZED_VIEWS = """\
DO $hop$
DECLARE
    matview regclass;
BEGIN
    FOR matview IN
        SELECT oid FROM pg_catalog.pg_class
        WHERE relkind = 'm' AND NOT relispopulated ORDER BY oid
    LOOP
        EXECUTE pg_catalog.format('REFRESH MATERIALIZED VIEW %s', matview);
    END LOOP;
END
$hop$;
"""


def split_at_post_data(schema: str) -> Tuple[str, str]:
    """
    Cut a `pg_dump --schema-only` where the data is to be loaded.

    Returns:
        What comes before the first index, constraint, trigger..., and the
        rest: empty when the schema has none.
    """
    for token in _TOKEN.finditer(schema):
        if not token.group().startswith('-- Name: '):
            continue
        header = _HEADER.fullmatch(token.group())
        if header and header.group(1) in POST_DATA_TYPES:
            return schema[:token.start()], schema[token.start():]
    return schema, ''
