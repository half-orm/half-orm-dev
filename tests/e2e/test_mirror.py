"""
End-to-end tests for mirrors.

A mirror is a clone whose origin is not the project's reference repository
(git_origin in .hop/config): typically a clone of a developer's clone. It
can apply a patch and be committed to on its ho-patch branch; everything
that writes to origin -- reserving a patch number, merging, releasing,
migrating -- is refused, and nothing reaches either repository.
"""

import pytest

from tests.e2e.conftest import run_cmd

pytestmark = pytest.mark.e2e

PATCH_ID = '1-mirror-table'


@pytest.fixture
def mirror(project_with_release):
    """A clone of the developer's clone, on the patch branch."""
    env = project_with_release
    run = env['run']
    project_dir = env['project_dir']

    run(['half_orm', 'dev', 'patch', 'create', PATCH_ID])
    (project_dir / 'Patches' / PATCH_ID / '01_table.sql').write_text(
        "CREATE TABLE mirror_table (id SERIAL PRIMARY KEY, label TEXT);\n")
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'patch files'])
    run(['git', 'push'])

    mirror_dir = project_dir.parent.parent / 'mirror'
    run_cmd(['git', 'clone', '-b', f'ho-patch/{PATCH_ID}',
             str(project_dir), str(mirror_dir)])
    run_cmd(['git', 'config', 'user.email', 'test@example.com'], cwd=mirror_dir)
    run_cmd(['git', 'config', 'user.name', 'Test User'], cwd=mirror_dir)

    cmd_env = dict(env['env'],
                   HALFORM_CONF_DIR=str(env['config_dir']),
                   PYTHONPATH=str(mirror_dir))

    def run_in_mirror(cmd, check=True, input_text=None):
        return run_cmd(cmd, cwd=mirror_dir, env=cmd_env,
                       input_text=input_text, check=check)

    env['mirror_dir'] = mirror_dir
    env['run_mirror'] = run_in_mirror
    yield env


def _refs(repository):
    return run_cmd(['git', 'for-each-ref', '--format=%(refname)'],
                   cwd=repository).stdout.split()


class TestMirror:

    def test_patch_apply_runs(self, mirror):
        result = mirror['run_mirror'](['half_orm', 'dev', 'patch', 'apply'])

        assert '01_table.sql' in result.stdout + result.stderr
        package = mirror['mirror_dir'] / mirror['db_name']
        assert any(package.rglob('mirror_table.py'))

    def test_generated_code_can_be_committed(self, mirror):
        run_mirror = mirror['run_mirror']
        run_mirror(['half_orm', 'dev', 'patch', 'apply'])

        run_mirror(['git', 'add', '.'])
        run_mirror(['git', 'commit', '-m', 'generated code'])

        log = run_mirror(['git', 'log', '-1', '--format=%s']).stdout.strip()
        assert log == 'generated code'

    @pytest.mark.parametrize('args, command_path', [
        (['patch', 'create', '2-from-mirror'], 'patch create'),
        (['patch', 'merge'], 'patch merge'),
        (['release', 'create', 'patch'], 'release'),
    ])
    def test_reserved_commands_are_refused(self, mirror, args, command_path):
        origin_refs = _refs(mirror['git_origin'])
        clone_refs = _refs(mirror['project_dir'])

        result = mirror['run_mirror'](['half_orm', 'dev', *args], check=False)

        assert result.returncode == 1
        assert f"'{command_path}' is not available in a mirror" in result.stderr
        assert _refs(mirror['git_origin']) == origin_refs
        assert _refs(mirror['project_dir']) == clone_refs

    def test_reference_written_as_file_url_is_not_a_mirror(self, project_with_release):
        """The reference repository named another way is still the reference."""
        env = project_with_release
        run = env['run']
        run(['git', 'remote', 'set-url', 'origin', f"file://{env['git_origin']}"])

        run(['half_orm', 'dev', 'patch', 'create', '3-still-reference'])

        assert 'refs/tags/ho-patch/3' in _refs(env['git_origin'])
