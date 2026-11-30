"""Keep your specs and docs true to your code."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("speckeeper")
except PackageNotFoundError:  # running from a source tree without an install
    __version__ = "0.0.0"
