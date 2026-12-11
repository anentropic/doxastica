"""
Backend adapters behind the :class:`doxastica.ports.BackendPort` seam.

This package re-exports only the zero-dependency :class:`InMemoryBackend`. It must never import
``.ladybug``: that would load the optional ``ladybug`` driver on every
``import doxastica.backends``. Callers import the Ladybug adapter from
``doxastica.backends.ladybug`` (``LadybugBackend.open(...)`` or ``.from_connection(...)``) and
pass it to ``MemoryCore``.
"""

from doxastica.backends.memory import InMemoryBackend

__all__ = ["InMemoryBackend"]
