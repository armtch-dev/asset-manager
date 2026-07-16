"""Integration connectors (JumpCloud, Intune) and the connector framework.

Importing this package registers the built-in connectors in ``CONNECTORS``.
"""

from app.integrations import intune, jumpcloud  # noqa: F401  (populates CONNECTORS)
from app.integrations.base import (
    CONNECTORS,
    Connector,
    ExternalDevice,
    ExternalUser,
    decrypt_settings,
    encrypt_settings,
)

__all__ = [
    "CONNECTORS",
    "Connector",
    "ExternalDevice",
    "ExternalUser",
    "decrypt_settings",
    "encrypt_settings",
]
