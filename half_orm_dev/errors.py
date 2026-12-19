"""
The exceptions shared by several modules (a module of its own: no import cycle).
"""


class HalfORMDevError(Exception):
    """
    What half_orm_dev refuses or could not do, with a message for the user.

    Every exception of half_orm_dev derives from it: the CLI shows its
    message, without a traceback (cli/expected_errors.py).
    """


class ReleaseManagerError(HalfORMDevError):
    """Base exception for ReleaseManager operations."""
    pass


class ReleaseVersionError(ReleaseManagerError):
    """Raised when version calculation or parsing fails."""
    pass


class ReleaseFileError(ReleaseManagerError):
    """Raised when release file operations fail."""
    pass


class PatchManagerError(HalfORMDevError):
    """Base exception for PatchManager operations."""
    pass


class RepoError(HalfORMDevError):
    pass


class OutdatedHalfORMDevError(RepoError):
    """Raised when installed half_orm_dev version is older than repository requirement."""
    def __init__(self, required_version: str, installed_version: str, base_dir=None):
        self.required_version = required_version
        self.installed_version = installed_version
        # The repository that asked: what the CLI does about it -- install the
        # version on a development machine, refuse on a production server --
        # depends on what kind of checkout it is.
        self.base_dir = base_dir
        super().__init__(
            f"Repository requires half_orm_dev == {required_version} "
            f"but {installed_version} is installed.\n"
            f"Please run: pip install half_orm_dev=={required_version}"
        )
