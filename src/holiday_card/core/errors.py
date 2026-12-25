"""Exceptions shared by the compiler and the modules it composes."""

from __future__ import annotations


class UnsupportedFeatureError(NotImplementedError):
    """Raised when the compiler encounters a Card feature not yet ported.

    The error message names the feature and the element for easy triage.
    """


class CardContentError(ValueError):
    """The user's content cannot be printed as asked (CLI: exit 2)."""


class MissingGlyphError(CardContentError):
    """The font that draws a text lacks one or more of its characters."""


class TextOverflowError(CardContentError):
    """A text does not fit the space it was given."""
