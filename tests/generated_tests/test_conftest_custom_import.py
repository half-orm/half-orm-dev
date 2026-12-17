"""
tests/conftest.py imports tests/custom_conftest.py whether tests/ is a
package or not: pytest is really run on a project of each kind.

pytest (import mode prepend) imports tests/conftest.py as `conftest`, with
tests/ on sys.path, when tests/ has no __init__.py; as `tests.conftest`,
with the parent of tests/ on sys.path, when it has one. The conftest of
2.0.0-a9 only imported `custom_conftest`, so in the second case its
fixtures were silently missing.
"""
import os
import subprocess
import sys
import textwrap

import pytest

from half_orm_dev import generated_tests as gt

PACKAGE = 'demo_pkg'

STUB_PACKAGE = '''\
MODEL = None


async def aconnect():
    pass


async def adisconnect():
    pass
'''

CUSTOM_CONFTEST = '''\
import pytest


@pytest.fixture
def answer():
    return 42
'''

TEST_USING_IT = '''\
def test_the_fixture_of_custom_conftest_is_found(answer):
    assert answer == 42
'''

TEST_WITHOUT_IT = '''\
def test_nothing_needed():
    assert True
'''


def _project(root, package, custom=CUSTOM_CONFTEST, test=TEST_USING_IT):
    (root / PACKAGE).mkdir(parents=True)
    (root / PACKAGE / '__init__.py').write_text(STUB_PACKAGE)
    tests = root / 'tests'
    tests.mkdir()
    (tests / 'conftest.py').write_text(gt.render_conftest(PACKAGE))
    if package:
        (tests / '__init__.py').write_text('')
    if custom is not None:
        (tests / 'custom_conftest.py').write_text(custom)
    (tests / 'test_it.py').write_text(test)
    return root


def _pytest(root):
    env = dict(os.environ, PYTHONPATH=str(root))
    env.pop('PYTEST_ADDOPTS', None)
    return subprocess.run(
        [sys.executable, '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'tests'],
        cwd=root, env=env, capture_output=True, text=True)


@pytest.mark.parametrize('package', [False, True], ids=['tests-not-a-package', 'tests-a-package'])
def test_a_fixture_of_custom_conftest_is_found(tmp_path, package):
    result = _pytest(_project(tmp_path, package))

    assert result.returncode == 0, result.stdout + result.stderr
    assert '1 passed' in result.stdout


@pytest.mark.parametrize('package', [False, True], ids=['tests-not-a-package', 'tests-a-package'])
def test_an_error_inside_custom_conftest_is_not_swallowed(tmp_path, package):
    broken = 'import a_module_that_does_not_exist\n' + CUSTOM_CONFTEST
    result = _pytest(_project(tmp_path, package, custom=broken))

    assert result.returncode != 0
    assert 'a_module_that_does_not_exist' in result.stdout + result.stderr


@pytest.mark.parametrize('package', [False, True], ids=['tests-not-a-package', 'tests-a-package'])
def test_no_custom_conftest_is_fine(tmp_path, package):
    result = _pytest(_project(tmp_path, package, custom=None, test=TEST_WITHOUT_IT))

    assert result.returncode == 0, result.stdout + result.stderr
    assert '1 passed' in result.stdout


def test_a_conftest_written_by_2_0_0a9_is_rewritten(tmp_path):
    previous = os.path.join(gt.TEMPLATE_DIRS, 'conftest_previous', '6_0fa7b75')
    with open(previous, encoding='utf-8') as f:
        a9 = gt._fingerprinted(f.read().format(package_name=PACKAGE))
    assert 'from custom_conftest import *' in a9  # the file of 2.0.0-a9
    path = tmp_path / 'conftest.py'
    path.write_text(a9)

    assert gt.conftest_state(path, PACKAGE) == 'write'


def test_a_conftest_of_2_0_0a9_reformatted_is_rewritten_too(tmp_path):
    """Without its fingerprint (lost to an editor), formatting aside."""
    previous = os.path.join(gt.TEMPLATE_DIRS, 'conftest_previous', '6_0fa7b75')
    with open(previous, encoding='utf-8') as f:
        a9 = f.read().format(package_name=PACKAGE)
    path = tmp_path / 'conftest.py'
    path.write_text(a9.replace('\n\n\n', '\n\n'))

    assert gt.conftest_state(path, PACKAGE) == 'write'
