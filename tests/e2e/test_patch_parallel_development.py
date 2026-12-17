"""
E2E test: two patches developed in parallel.

Both branches are cut from the release before either is merged, so
neither carries the other's patch directory. Once the first is merged,
rebuilding the release context means replaying it. Since 2.1 (#93),
`patch merge` writes nothing on the other patch branches: `patch apply`
reads Patches/staged/{id} on the release branch. A developer pushing on
their patch branch is never in the way of someone else's merge.
"""
import pytest


pytestmark = pytest.mark.e2e


class TestParallelPatchDevelopment:
    """A branch cut before another patch was staged can still be applied."""

    def test_apply_after_another_patch_was_staged(self, project_with_release):
        env = project_with_release
        run = env['run']
        project_dir = env['project_dir']
        version = env['release_version']
        release_branch = f'ho-release/{version}'

        # Both branches cut before either is merged.
        run(['git', 'checkout', release_branch])
        run(['half_orm', 'dev', 'patch', 'create', '1-alpha'])
        run(['git', 'checkout', release_branch])
        run(['half_orm', 'dev', 'patch', 'create', '2-beta'])

        run(['git', 'checkout', 'ho-patch/1-alpha'])
        (project_dir / 'Patches' / '1-alpha' / '01_alpha.sql').write_text(
            'CREATE TABLE alpha (id SERIAL PRIMARY KEY);'
        )
        run(['half_orm', 'dev', 'patch', 'apply'])
        run(['git', 'add', '.'])
        run(['git', 'commit', '-m', 'Add alpha'])
        beta_on_origin = run(['git', 'rev-parse', 'origin/ho-patch/2-beta']).stdout
        run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n')

        # The merge of 1-alpha wrote nothing on ho-patch/2-beta: a push
        # there could not have been refused, nor refused it.
        run(['git', 'fetch', 'origin'])
        assert run(['git', 'rev-parse', 'origin/ho-patch/2-beta']).stdout == beta_on_origin
        run(['git', 'checkout', 'ho-patch/2-beta'])
        assert not (project_dir / 'Patches' / 'staged' / '1-alpha').exists()

        # The release context is replayed all the same: 1-alpha is read on
        # ho-release/0.1.0.
        (project_dir / 'Patches' / '2-beta' / '01_beta.sql').write_text(
            'CREATE TABLE beta (id SERIAL PRIMARY KEY, '
            'alpha_id INT REFERENCES alpha(id));'
        )
        result = run(['half_orm', 'dev', 'patch', 'apply'], check=False)
        assert result.returncode == 0, (
            f"patch apply should replay 1-alpha then apply 2-beta.\n"
            f"STDOUT: {result.stdout}\nSTDERR: {result.stderr}"
        )

        # The FK proves alpha existed when beta was applied.
        run(['git', 'add', '.'])
        run(['git', 'commit', '-m', 'Add beta'])
        run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n')

        toml_content = (
            project_dir / '.hop' / 'releases' / f'{version}-patches.toml'
        ).read_text()
        assert '1-alpha' in toml_content and '2-beta' in toml_content

        # The release has both patches, and nothing of 1-alpha was lost by
        # merging a branch that never had its staged directory.
        files = run(['git', 'ls-tree', '-r', '--name-only', release_branch]).stdout.split()
        assert 'Patches/staged/1-alpha/01_alpha.sql' in files
        assert 'Patches/staged/2-beta/01_beta.sql' in files
