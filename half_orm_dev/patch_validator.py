"""
Patch ID validation and normalization for half-orm-dev.

This module provides validation and normalization of patch identifiers
used in the patch-centric workflow.
"""

import re
from typing import Optional
from dataclasses import dataclass

from half_orm_dev.errors import HalfORMDevError


class InvalidPatchIdError(HalfORMDevError):
    """Raised when patch ID format is invalid."""
    pass


@dataclass
class PatchInfo:
    """Information about a validated patch ID."""
    original_id: str
    normalized_id: str
    ticket_number: Optional[str]
    description: Optional[str]
    is_numeric_only: bool


class PatchValidator:
    """
    Validates and normalizes patch IDs for the patch-centric workflow.

    Handles both formats:
    - Numeric only: "456" -> generates description if possible
    - Full format: "456-user-authentication" -> validates format

    Examples:
        validator = PatchValidator()

        # Numeric patch ID
        info = validator.validate_patch_id("456")
        # Returns: PatchInfo(original_id="456", normalized_id="456", ...)

        # Full patch ID
        info = validator.validate_patch_id("456-user-authentication")
        # Returns: PatchInfo(original_id="456-user-authentication",
        #                   normalized_id="456-user-authentication", ...)

        # Invalid format raises exception
        try:
            validator.validate_patch_id("invalid@patch")
        except InvalidPatchIdError as e:
            print(f"Invalid patch ID: {e}")
    """

    # Regex patterns for validation
    NUMERIC_PATTERN = re.compile(r'^\d+$')
    # Words are separated by '-' or '_' (one at a time, never leading or
    # trailing): a branch name taken from a ticket title often keeps the
    # underscores of an identifier it mentions.
    FULL_PATTERN = re.compile(r'^\d+-[a-z0-9]+(?:[-_][a-z0-9]+)*$')
    DESCRIPTION_PATTERN = re.compile(r'^[a-z0-9]+(?:[-_][a-z0-9]+)*$')

    def __init__(self):
        """Initialize patch validator."""
        pass

    def validate_patch_id(self, patch_id: str) -> PatchInfo:
        """
        Validate and parse a patch ID.

        Args:
            patch_id: The patch identifier to validate

        Returns:
            PatchInfo object with parsed information

        Raises:
            InvalidPatchIdError: If patch ID format is invalid

        Examples:
            # Numeric ID
            info = validator.validate_patch_id("456")
            assert info.ticket_number == "456"
            assert info.is_numeric_only == True

            # Full ID
            info = validator.validate_patch_id("456-user-auth")
            assert info.ticket_number == "456"
            assert info.description == "user-auth"
            assert info.is_numeric_only == False
        """
        if not patch_id or not patch_id.strip():
            raise InvalidPatchIdError("Patch ID cannot be empty")

        patch_id = patch_id.strip().lstrip('0') or '0'

        # Check for numeric-only format
        if self.NUMERIC_PATTERN.match(patch_id):
            return PatchInfo(
                original_id=patch_id,
                normalized_id=patch_id,
                ticket_number=int(patch_id),
                description=None,
                is_numeric_only=True
            )

        # Check for full format (number-description)
        if self.FULL_PATTERN.match(patch_id):
            parts = patch_id.split('-', 1)
            ticket_number = int(parts[0])
            description = parts[1]

            return PatchInfo(
                original_id=patch_id,
                normalized_id=patch_id,
                ticket_number=ticket_number,
                description=description,
                is_numeric_only=False
            )

        # If we get here, format is invalid
        if not patch_id[0].isdigit():
            raise InvalidPatchIdError("Patch ID must start with a ticket number")
        else:
            raise InvalidPatchIdError(
                f"Invalid patch ID format: '{patch_id}'. "
                f"Expected formats: '123' or '123-description' (lowercase, words separated by hyphens or underscores)"
            )
