"""
A project created with half-orm-dev 2.0 migrates to 2.1 (#92).

The project is made by the last 2.0 release, installed from its git tag in
a virtual environment of its own: init, a release, a merged patch, and a
patch in progress with a commit not pushed. Then `half_orm dev migrate`
of this working tree moves the state of the project to ho-state, checked
out at .hop/, and the workflow goes on to production.
"""

import subprocess
import sys

import pytest

from tests.e2e.conftest import installed_hop_version, pg_port, run_cmd

PREVIOUS_TAG = '2.0.0-a11'
REPO_ROOT = __import__('pathlib').Path(__file__).resolve().parents[2]


@pytest.fixture(scope='session')
def previous_half_orm(tmp_path_factory):
    """The `half_orm` script of half-orm-dev PREVIOUS_TAG, in a venv of its own.

    Built from the git tag of this repository; its dependencies come from
    the package index, so the test is skipped when it cannot be reached.
    """
    base = tmp_path_factory.mktemp('hop_previous')
    src, venv = base / 'src', base / 'venv'
    src.mkdir()
    archive = subprocess.run(['git', 'archive', PREVIOUS_TAG], cwd=REPO_ROOT,
                             capture_output=True, check=True).stdout
    subprocess.run(['tar', '-x', '-C', str(src)], input=archive, check=True)
    subprocess.run([sys.executable, '-m', 'venv', '--without-pip', str(venv)], check=True)
    installed = subprocess.run(
        [sys.executable, '-m', 'pip', '--python', str(venv / 'bin' / 'python'),
         'install', '-q', str(src)], capture_output=True, text=True)
    if installed.returncode != 0:
        pytest.skip(f"half-orm-dev {PREVIOUS_TAG} could not be installed:\n{installed.stderr}")
    return str(venv / 'bin' / 'half_orm')


@pytest.fixture
def project_of_2_0(e2e_environment, previous_half_orm):
    """A project made by half-orm-dev 2.0: release 0.1.0 with 1-author
    merged, and ho-patch/2-post applied and committed, not pushed."""
    env = e2e_environment
    work_dir = env['work_dir']
    config_dir = work_dir.parent / '.half_orm'
    config_dir.mkdir(exist_ok=True)
    (config_dir / env['db_name']).write_text(
        f"[database]\nname = {env['db_name']}\nuser = {env['db_user']}\n"
        f"host = localhost\nport = {pg_port()}\n"
        + (f"password = {env['db_password']}\n" if env['db_password'] else ''))
    project_dir = work_dir / env['db_name']
    cmd_env = dict(env['env'], HALFORM_CONF_DIR=str(config_dir),
                   PYTHONPATH=str(project_dir))

    def run(cmd, input_text=None, check=True, cwd=project_dir):
        result = run_cmd(cmd, cwd=cwd, env=cmd_env, input_text=input_text, check=False)
        assert not check or result.returncode == 0, (
            f"{' '.join(map(str, cmd))} exited with {result.returncode}\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}")
        return result

    def old(*args, input_text=None, check=True):
        return run([previous_half_orm, 'dev', *args], input_text=input_text, check=check)

    run([previous_half_orm, 'dev', 'init', env['db_name'],
         '--git-origin', str(env['git_origin']), '--user', env['db_user'],
         '--password', env['db_password'] or ''], input_text='y\n', cwd=work_dir)
    run(['git', 'config', 'user.email', 'test@example.com'])
    run(['git', 'config', 'user.name', 'Test User'])
    assert '2.0.0' in (project_dir / '.hop' / 'config').read_text()

    old('release', 'create', 'minor')
    old('patch', 'create', '1-author')
    (project_dir / 'Patches' / '1-author' / '01_author.sql').write_text(
        "CREATE TABLE author (id SERIAL PRIMARY KEY, name TEXT NOT NULL);\n")
    old('patch', 'apply')
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'author'])
    old('patch', 'merge', input_text='y\n')

    run(['git', 'checkout', 'ho-release/0.1.0'])
    old('patch', 'create', '2-post')
    (project_dir / 'Patches' / '2-post' / '01_post.sql').write_text(
        "CREATE TABLE post (id SERIAL PRIMARY KEY, title TEXT NOT NULL,\n"
        "                   author_id INT REFERENCES author(id));\n")
    old('patch', 'apply')
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'post, not pushed'])

    env.update(project_dir=project_dir, run=run, old=old)
    return env


def test_project_of_2_0_migrates_to_ho_state(project_of_2_0):
    env = project_of_2_0
    run, project_dir = env['run'], env['project_dir']
    unpushed = run(['git', 'rev-parse', 'HEAD']).stdout.strip()

    migrated = run(['half_orm', 'dev', 'migrate'], input_text='yes\n')
    # The 2.1.0-a1 note is announced under its own version, before the
    # prompt; nothing claims .hop/ was copied to the branches (#96).
    out = migrated.stdout
    title = '  half-orm-dev 2.1.0-a1\n    • `.hop/` is the branch `ho-state`\n'
    assert title in out, out
    assert out.index(title) < out.index('BREAKING_CHANGES-2.1.0-a1.md') < out.index('Proceed?'), out
    assert 'Synced .hop/' not in out, out

    # ho-state on the origin holds the state of the project, at its root.
    run(['git', 'fetch', 'origin'])
    files = run(['git', 'ls-tree', '-r', '--name-only', 'origin/ho-state']).stdout.split()
    assert 'config' in files
    assert 'releases/0.1.0-patches.toml' in files
    assert any(f.startswith('model/') for f in files), files
    config = run(['git', 'show', 'origin/ho-state:config']).stdout
    assert installed_hop_version() in config

    # No code branch tracks .hop/ any more, on the origin.
    branches = run(['git', 'for-each-ref', '--format=%(refname:short)',
                    'refs/remotes/origin']).stdout.split()
    code = [b for b in branches if b != 'origin/ho-state' and b != 'origin/HEAD']
    assert {'origin/ho-prod', 'origin/ho-release/0.1.0',
            'origin/ho-staged/1-author'} <= set(code), code
    for branch in code:
        assert run(['git', 'ls-tree', branch, '.hop']).stdout == '', branch

    # The release branch keeps the modules and tests of its staged patch:
    # they are regenerated with the release context, not deleted.
    package = env['db_name']
    release_files = run(['git', 'ls-tree', '-r', '--name-only', 'origin/ho-release/0.1.0']).stdout.split()
    assert f'{package}/public/author.py' in release_files
    assert 'tests/public/author/constraints.txt' in release_files

    # In this clone, .hop/ is the worktree of ho-state; the work in
    # progress is still there, on the branch the migration was run from.
    assert run(['git', '-C', '.hop', 'rev-parse', '--abbrev-ref', 'HEAD']).stdout.strip() == 'ho-state'
    assert (project_dir / '.hop' / 'releases' / '0.1.0-patches.toml').exists()
    assert run(['git', 'rev-parse', '--abbrev-ref', 'HEAD']).stdout.strip() == 'ho-patch/2-post'
    assert run(['git', 'merge-base', '--is-ancestor', unpushed, 'HEAD'], check=False).returncode == 0

    # This migration cannot be reverted: 2.0 does not know ho-state (#94).
    refs = run(['git', 'ls-remote', 'origin']).stdout
    result = run(['half_orm', 'dev', 'revert-migration'], check=False)
    assert result.returncode != 0
    assert 'cannot be reverted' in result.stdout + result.stderr
    assert run(['git', 'ls-remote', 'origin']).stdout == refs

    # half-orm-dev 2.0 does not work on the migrated repository (it would
    # not see the state, in ho-state): it installs the version required.
    # Its venv has no pip here, so it stops there, having changed nothing.
    heads = run(['git', 'for-each-ref']).stdout
    refused = env['old']('patch', 'apply', check=False)
    assert refused.returncode == 1
    assert f'requires half-orm-dev {installed_hop_version()}' in refused.stdout, refused.stdout
    assert run(['git', 'for-each-ref']).stdout == heads
    assert run(['git', 'status', '--porcelain']).stdout == ''

    # The workflow goes on with 2.1, up to production.
    run(['half_orm', 'dev', 'patch', 'apply'])
    run(['git', 'add', '.'])
    run(['git', 'commit', '-m', 'post, regenerated', '--allow-empty'])
    run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n')
    run(['git', 'checkout', 'ho-release/0.1.0'])
    run(['half_orm', 'dev', 'release', 'promote', 'rc'])
    run(['half_orm', 'dev', 'release', 'promote', 'prod'])

    run(['git', 'fetch', 'origin', '--tags'])
    assert 'v0.1.0' in run(['git', 'tag']).stdout.split()
    assert run(['git', 'ls-tree', 'origin/ho-prod', '.hop']).stdout == ''
    prod = run(['git', 'show', 'origin/ho-state:releases/0.1.0.txt'], check=False)
    assert prod.returncode == 0, run(['git', 'ls-tree', '-r', '--name-only', 'origin/ho-state']).stdout


def test_production_server_of_2_0_upgrades_after_the_migration(project_of_2_0, previous_half_orm):
    """A production server deployed with 2.0 is not migrated (migrate is the
    development's): once the repository is, `upgrade` of 2.1 sets .hop/ up
    on it and brings the new release into its database."""
    env = project_of_2_0
    run, old = env['run'], env['old']
    work_dir = env['work_dir']

    # 0.1.0 in production, with 1-author (2-post stays in 0.1.0 for now:
    # detached at promotion, it goes to 0.1.1 below).
    run(['git', 'checkout', 'ho-patch/2-post'])
    run(['git', 'push', 'origin', 'ho-patch/2-post'])
    run(['git', 'checkout', 'ho-prod'])
    old('release', 'promote', 'prod', input_text='y\n')

    # The production server, deployed with 2.0.
    prod_db = f"{env['db_name']}_prod"
    from tests.e2e.conftest import pg_port as _port
    prod_conf = work_dir.parent / '.half_orm_prod'
    prod_conf.mkdir()
    (prod_conf / prod_db).write_text(
        f"[database]\nname = {prod_db}\nuser = {env['db_user']}\nhost = localhost\n"
        f"port = {_port()}\n"
        + (f"password = {env['db_password']}\n" if env['db_password'] else '')
        + "production = True\n")
    prod_env = dict(env['env'], HALFORM_CONF_DIR=str(prod_conf))
    prod_dir = work_dir / 'production'

    def prod(cmd, input_text=None, check=True):
        result = run_cmd(cmd, cwd=prod_dir if prod_dir.exists() else work_dir,
                         env=prod_env, input_text=input_text, check=False)
        assert not check or result.returncode == 0, (
            f"{' '.join(map(str, cmd))} exited with {result.returncode}\n"
            f"STDOUT:\n{result.stdout}\nSTDERR:\n{result.stderr}")
        return result

    try:
        prod([previous_half_orm, 'dev', 'clone', str(env['git_origin']),
              '--database-name', prod_db, '--user', env['db_user'],
              '--password', env['db_password'] or '', '--dest-dir', 'production',
              '--production'], input_text='y\n')
        assert (prod_dir / '.hop' / 'config').exists()

        # Development migrates, then puts 2-post in production as 0.1.1.
        run(['half_orm', 'dev', 'migrate'], input_text='yes\n')
        run(['git', 'checkout', 'ho-prod'])
        run(['half_orm', 'dev', 'release', 'create', 'patch'])
        run(['half_orm', 'dev', 'release', 'attach-patch', '2-post'], input_text='y\n')
        run(['git', 'checkout', 'ho-patch/2-post'])
        run(['half_orm', 'dev', 'patch', 'apply'])
        run(['git', 'add', '.'])
        run(['git', 'commit', '-m', 'post, in 0.1.1', '--allow-empty'])
        run(['half_orm', 'dev', 'patch', 'merge'], input_text='y\n')
        run(['git', 'checkout', 'ho-release/0.1.1'])
        run(['half_orm', 'dev', 'release', 'promote', 'prod'])

        # The server, with 2.1: upgrade.
        prod(['half_orm', 'dev', 'upgrade', '--skip-backup'], input_text='\ny\n')
        assert prod(['git', '-C', '.hop', 'rev-parse', '--abbrev-ref', 'HEAD']).stdout.strip() == 'ho-state'
        tables = prod(['psql', '-h', 'localhost', '-p', str(_port()), '-U', env['db_user'],
                       '-d', prod_db, '-Atc', "select string_agg(tablename, ',' order by tablename) "
                       "from pg_tables where schemaname = 'public'"]).stdout.strip()
        assert tables == 'author,post', tables
        assert prod(['git', 'status', '--porcelain']).stdout == ''
    finally:
        run_cmd(['dropdb', '-h', 'localhost', '-p', str(_port()), '-U', env['db_user'],
                 '--if-exists', '--force', prod_db], env=prod_env, check=False)
