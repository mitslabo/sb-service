"""sb_service — SeleniumBase CDP Manager service."""

from sb_service.auth import KeyStore
from sb_service.manager import CDPEndpoint, SBCDPManager

__all__ = ["SBCDPManager", "CDPEndpoint", "KeyStore"]
__version__ = "2.0.0"
