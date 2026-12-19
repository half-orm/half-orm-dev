"""
The exceptions shared by several modules (a module of its own: no import cycle).
"""


class ReleaseManagerError(Exception):
    """Base exception for ReleaseManager operations."""
    pass


class ReleaseVersionError(ReleaseManagerError):
    """Raised when version calculation or parsing fails."""
    pass


class ReleaseFileError(ReleaseManagerError):
    """Raised when release file operations fail."""
    pass


class PatchManagerError(Exception):
    """Base exception for PatchManager operations."""
    pass


class RepoError(Exception):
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
