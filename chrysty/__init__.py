"""chrysty: connect a device (a robot, a camera box, a sensor) to its app in chrysty.

Published on PyPI as `chrysty` (MIT). The protocol: devices/PROTOCOL.md in Mugen Chrysty's repository.
"""

from .device import DEFAULT_LINE, LIB, Device, LineRefused, PairError, __version__

__all__ = ["Device", "PairError", "LineRefused", "DEFAULT_LINE", "LIB", "__version__"]
