"""
End-to-end test: `patch create` off a release branch (#60).

It used to stop with "Must be on ho-release/X.Y.Z branch". Off a release
branch, --release X.Y.Z puts the patch in a release in progress and
--new-release LEVEL creates one for it. Without a terminal, as here, one of
them is required. The patch number is checked before a release is created.
"""

import tomllib

import pytest

pytestmark = pytest.mark.e2e


def _patches(run, version):
    toml = run(['git', 'show', f'ho-release/{version}:.hop/releases/{version}-patches.toml']).stdout
    patches = tomllib.loads(toml).get('patches', {})
    return {patch_id: info['status'] for patch_id, info in patches.items()}


def _remote_releases(run):
    heads = run(['git', 'ls-remote', '--heads', 'origin']).stdout
    return sorted(line.split('refs/heads/ho-release/')[1]
                  for line in heads.splitlines() if 'refs/heads/ho-release/' in line)


@pytest.mark.integration
class TestPatchCreateAnyBranch:

    def test_without_option_names_them(self, initialized_project):
        run = initialized_project['run']
        run(['git', 'checkout', 'ho-prod'])

        result = run(['half_orm', 'dev', 'patch', 'create', '1-first'], check=False)

        assert result.returncode != 0
        assert '--release X.Y.Z' in result.stderr
        assert '--new-release patch|minor|major' in result.stderr
        assert _remote_releases(run) == []

    def test_new_release(self, initialized_project):
        run = initialized_project['run']
        run(['git', 'checkout', 'ho-prod'])

        run(['half_orm', 'dev', 'patch', 'create', '1-first', '--new-release', 'minor'])

        assert run(['git', 'branch', '--show-current']).stdout.strip() == 'ho-patch/1-first'
        assert _remote_releases(run) == ['0.1.0']
        assert _patches(run, '0.1.0') == {'1-first': 'candidate'}

    def test_release_from_a_patch_branch(self, project_with_release):
        run = project_with_release['run']
        run(['half_orm', 'dev', 'patch', 'create', '1-first'])
        assert run(['git', 'branch', '--show-current']).stdout.strip() == 'ho-patch/1-first'

        run(['half_orm', 'dev', 'patch', 'create', '2-second', '--release', '0.1.0'])

        assert run(['git', 'branch', '--show-current']).stdout.strip() == 'ho-patch/2-second'
        assert _patches(run, '0.1.0') == {'1-first': 'candidate', '2-second': 'candidate'}

    def test_unknown_release(self, project_with_release):
        run = project_with_release['run']
        run(['git', 'checkout', 'ho-prod'])

        result = run(['half_orm', 'dev', 'patch', 'create', '1-first', '--release', '0.2.0'],
                     check=False)

        assert result.returncode != 0
        assert '0.2.0 is not in progress' in result.stderr
        assert run(['git', 'branch', '--show-current']).stdout.strip() == 'ho-prod'

    def test_number_taken_creates_no_release(self, project_with_release):
        run = project_with_release['run']
        run(['half_orm', 'dev', 'patch', 'create', '1-first'])

        result = run(['half_orm', 'dev', 'patch', 'create', '1-again', '--new-release', 'major'],
                     check=False)

        assert result.returncode != 0
        assert 'Patch 1-first is already in release 0.1.0 (candidate)' in result.stderr
        assert _remote_releases(run) == ['0.1.0']

    def test_number_of_a_detached_patch(self, project_with_release):
        """#64: the refusal names the detached patch and how to attach it."""
        run = project_with_release['run']
        run(['half_orm', 'dev', 'patch', 'create', '1-first'])
        run(['git', 'checkout', 'ho-release/0.1.0'])
        run(['half_orm', 'dev', 'patch', 'detach', '1-first', '--force'])

        result = run(['half_orm', 'dev', 'patch', 'create', '1-again'], check=False)

        assert result.returncode != 0
        assert 'Patch 1-first is detached (branch ho-detached/1-first)' in result.stderr
        assert 'half_orm dev release attach-patch 1-first' in result.stderr
