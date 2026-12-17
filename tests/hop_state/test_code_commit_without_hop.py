"""
release hotfix from a tag of before 2.1 (#92): the release branch starts from
a commit on top of the tag without .hop/, built off the working tree.
"""
import subprocess

from half_orm_dev.git_transaction import GitTransaction
from half_orm_dev.hop_state import code_commit_without_hop


def git(cwd, *args):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True,
                          text=True).stdout


def _repo(tmp_path, with_hop):
    git(tmp_path, 'init', '-q', '-b', 'ho-prod')
    git(tmp_path, 'config', 'user.name', 'test')
    git(tmp_path, 'config', 'user.email', 'test@example.org')
    (tmp_path / 'app.py').write_text('print(1)\n')
    (tmp_path / '.gitignore').write_text('*.pyc\n.hop/local_config\n')
    if with_hop:
        (tmp_path / '.hop').mkdir()
        (tmp_path / '.hop' / 'config').write_text('[halfORM]\n')
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-q', '-m', 'release')
    git(tmp_path, 'tag', 'v1.0.0')
    return git(tmp_path, 'rev-parse', 'v1.0.0^{commit}').strip()


def test_a_tag_of_before_2_1_gets_a_commit_without_hop(tmp_path):
    tag = _repo(tmp_path, with_hop=True)
    tx = GitTransaction(str(tmp_path))

    start = code_commit_without_hop(tx, tag, 'without .hop/')

    assert start != tag
    assert git(tmp_path, 'rev-parse', f'{start}^').strip() == tag
    assert git(tmp_path, 'ls-tree', '-r', '--name-only', start).split() == ['.gitignore', 'app.py']
    gitignore = git(tmp_path, 'show', f'{start}:.gitignore').splitlines()
    assert '/.hop/' in gitignore and '*.pyc' in gitignore
    assert '.hop/local_config' not in gitignore
    assert git(tmp_path, 'status', '--porcelain') == ''  # working tree untouched


def test_a_tag_of_2_1_is_used_as_it_is(tmp_path):
    tag = _repo(tmp_path, with_hop=False)
    tx = GitTransaction(str(tmp_path))

    assert code_commit_without_hop(tx, tag, 'without .hop/') == tag
