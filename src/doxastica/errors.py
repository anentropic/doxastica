"""
Exceptions raised by the doxastica core.

``BackendDependencyError`` subclasses both ``DoxasticaError`` and ``ImportError``, so callers
can catch it as either: a domain error, or the import failure it stands in for.
"""


class DoxasticaError(Exception):
    """Base class for all doxastica errors."""


class WorldScopeContractionError(DoxasticaError):
    """Raised when ``contract()`` is attempted on a privileged world scope."""


class BackendDependencyError(DoxasticaError, ImportError):
    """Raised when a backend's optional driver is not installed (e.g. ``doxastica[ladybug]``)."""
