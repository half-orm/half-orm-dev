"""
Undefined names in the project's code (#77): shown by `patch apply` and by
the pre-commit hook (the commit goes through), refused by `patch merge`;
`# noqa: F821` marks a name injected at run time.
"""
import pytest

CLASS_BODY_MARKER = "        #>>> PLACE YOUR CODE BELOW THIS LINE. DO NOT REMOVE THIS LINE!\n"


@pytest.mark.e2e
def test_undefined_names_shown_then_refused_at_merge(project_with_release):
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']
    db = env['db_name']

    run(['half_orm', 'dev', 'patch', 'create', '1-post'])
    (project_dir / 'Patches' / '1-post' / '01_post.sql').write_text(
        "CREATE TABLE post (id SERIAL PRIMARY KEY, title TEXT);\n")
    run(['half_orm', 'dev', 'patch', 'apply'])

    module = project_dir / db / 'public' / 'post.py'
    module.write_text(
        module.read_text()
        + "\n    def trending(self, days):\n"
          "        return MODEL.execute_function('trending', dayz)\n")

    # ── patch apply shows them
    applied = run(['half_orm', 'dev', 'patch', 'apply'])
    assert f"{db}/public/post.py" in applied.stdout, applied.stdout
    assert "undefined name 'MODEL'" in applied.stdout, applied.stdout
    assert "undefined name 'dayz'" in applied.stdout, applied.stdout

    # ── the hook shows them on the staged file; the commit goes through
    run(['git', 'add', '-A'])
    committed = run(['git', 'commit', '-m', 'trending posts'])
    assert "undefined name 'dayz'" in committed.stdout + committed.stderr, (
        committed.stdout + committed.stderr)

    # ── patch merge refuses them
    refused = run(['half_orm', 'dev', 'patch', 'merge', '--force'], check=False)
    output = refused.stdout + refused.stderr
    assert refused.returncode != 0, output
    assert 'not merged' in output and "undefined name 'MODEL'" in output, output

    # ── fixed (one name), the other marked as injected: merged
    module.write_text(module.read_text()
                      .replace("'trending', dayz)", "'trending', days)  # noqa: F821"))
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'commit', '-am', 'fix the typo'])
    merged = run(['half_orm', 'dev', 'patch', 'merge', '--force'], check=False)
    assert merged.returncode == 0, merged.stdout + merged.stderr
    assert 'No undefined names' in merged.stdout, merged.stdout
