"""Tests for _git_origin_to_https URL conversion utility."""

import tomllib

import pytest
from half_orm_dev.config import (
    _git_origin_to_https, _set_pyproject_homepage, _homepage_is_valid,
)


@pytest.mark.parametrize("input_url, expected", [
    # SSH git@ form
    ("git@github.com:user/repo.git",      "https://github.com/user/repo"),
    ("git@github.com:user/repo",          "https://github.com/user/repo"),
    ("git@gitlab.com:org/project.git",    "https://gitlab.com/org/project"),
    ("git@bitbucket.org:user/repo.git",   "https://bitbucket.org/user/repo"),
    ("git@git.example.com:team/proj.git", "https://git.example.com/team/proj"),
    # HTTPS — passthrough
    ("https://github.com/user/repo.git",  "https://github.com/user/repo"),
    ("https://github.com/user/repo",      "https://github.com/user/repo"),
    ("https://git.example.com/u/r.git",   "https://git.example.com/u/r"),
    # git:// protocol
    ("git://github.com/user/repo.git",    "https://github.com/user/repo"),
    ("git://github.com/user/repo",        "https://github.com/user/repo"),
    # ssh:// protocol
    ("ssh://git@github.com/user/repo.git", "https://github.com/user/repo"),
    ("ssh://github.com/user/repo.git",     "https://github.com/user/repo"),
    ("ssh://git@github.com:2222/user/repo.git", "https://github.com/user/repo"),
    # scp-like with another user
    ("joel@git.example.com:team/proj.git", "https://git.example.com/team/proj"),
    ("git.example.com:team/proj.git",     "https://git.example.com/team/proj"),
    # Credentials are not published; an HTTPS port is kept
    ("https://user:token@git.example.com/u/r.git", "https://git.example.com/u/r"),
    ("https://git.example.com:8443/u/r.git",       "https://git.example.com:8443/u/r"),
    ("http://git.example.com/u/r",                 "http://git.example.com/u/r"),
    # No network address: no Homepage (setuptools requires a host)
    ("/home/me/repos/project.git",        ""),
    ("/home/me/repos/project.git/",       ""),
    ("../project.git",                    ""),
    ("project.git",                       ""),
    ("file:///home/me/repos/project.git", ""),
    ("C:\\repos\\project.git",            ""),
    # Edge cases
    ("",   ""),
    ("   ", ""),
])
def test_git_origin_to_https(input_url, expected):
    assert _git_origin_to_https(input_url) == expected

PYPROJECT = """[project]
name = "p"
dependencies = [
    "half_orm_dev==2.0.0",
]

[project.urls]
Homepage = "/home/me/repos/project"

[tool.setuptools.packages.find]
where = ["."]
"""


class TestSetPyprojectHomepage:
    def test_replaced(self):
        text = _set_pyproject_homepage(PYPROJECT, "https://example.com/p")
        assert 'Homepage = "https://example.com/p"\n' in text
        assert "/home/me" not in text

    def test_removed_with_its_empty_table(self):
        text = _set_pyproject_homepage(PYPROJECT, "")
        assert "Homepage" not in text
        assert "[project.urls]" not in text
        assert "[tool.setuptools.packages.find]" in text
        tomllib.loads(text)

    def test_removed_other_urls_kept(self):
        text = _set_pyproject_homepage(PYPROJECT.replace(
            'Homepage = "/home/me/repos/project"\n',
            'Homepage = "/home/me/repos/project"\nIssues = "https://example.com/i"\n'), "")
        assert "[project.urls]\nIssues" in text
        assert tomllib.loads(text)["project"]["urls"] == {"Issues": "https://example.com/i"}

    def test_removed_when_the_table_ends_the_file(self):
        text = _set_pyproject_homepage(
            '[project]\nname = "p"\n\n[project.urls]\nHomepage = "x"\n', "")
        assert tomllib.loads(text) == {"project": {"name": "p"}}

    def test_added_to_an_existing_table(self):
        text = _set_pyproject_homepage(
            '[project]\nname = "p"\n\n[project.urls]\nIssues = "https://e.com/i"\n',
            "https://e.com")
        assert tomllib.loads(text)["project"]["urls"] == {
            "Homepage": "https://e.com", "Issues": "https://e.com/i"}

    def test_added_with_its_table(self):
        text = _set_pyproject_homepage('[project]\nname = "p"\n', "https://e.com")
        assert tomllib.loads(text)["project"]["urls"] == {"Homepage": "https://e.com"}

    def test_template_without_origin_url_is_valid_toml(self):
        from pathlib import Path
        from half_orm_dev.utils import TEMPLATE_DIRS
        template = (Path(TEMPLATE_DIRS) / "pyproject.toml").read_text()
        text = _set_pyproject_homepage(template.format(
            dbname="p", package_name="p", half_orm_dev_version="2.0.0",
            homepage=""), "")
        assert "urls" not in tomllib.loads(text)["project"]


@pytest.mark.parametrize("homepage, valid", [
    ('Homepage = "https://example.com/p"', True),
    ('Homepage = "/home/me/repos/project"', False),
    ('Homepage = ""', False),
    ('Homepage = "file:///home/me/repos/project"', False),
    ('', True),
])
def test_homepage_is_valid(homepage, valid):
    assert _homepage_is_valid(f'[project.urls]\n{homepage}\n') is valid
