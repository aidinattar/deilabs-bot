from typing import TYPE_CHECKING

from .config import DeilabsConfig, DEILABS_URL, LAB_IN_OUT_URL

if TYPE_CHECKING:
    from .client import DeilabsClient

__all__ = ["DeilabsConfig", "DeilabsClient", "DEILABS_URL", "LAB_IN_OUT_URL"]


def __getattr__(name):
    # Loaded on demand: the totem runs where Playwright is not installed.
    if name == "DeilabsClient":
        from .client import DeilabsClient

        return DeilabsClient
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
