"""Integration connectors (JumpCloud, Intune) and the connector framework.

Importing this package registers the built-in connectors in ``CONNECTORS`` and
the warranty lookups in ``WARRANTY_LOOKUPS``.
"""

from app.integrations import (  # noqa: F401  (populates CONNECTORS)  # noqa: F401  (populates WARRANTY_LOOKUPS)
    apple_warranty,
    dell_warranty,
    hp_warranty,
    intune,
    jumpcloud,
    lenovo_warranty,
)
from app.integrations.base import (
    CONNECTORS,
    Connector,
    ExternalDevice,
    ExternalUser,
    decrypt_settings,
    encrypt_settings,
)
from app.integrations.warranty_base import WARRANTY_LOOKUPS, WarrantyLookup, WarrantyResult

__all__ = [
    "CONNECTORS",
    "WARRANTY_LOOKUPS",
    "Connector",
    "ExternalDevice",
    "ExternalUser",
    "WarrantyLookup",
    "WarrantyResult",
    "decrypt_settings",
    "encrypt_settings",
]
