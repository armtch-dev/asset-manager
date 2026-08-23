"""HP warranty lookup — placeholder connector.

HP's public warranty check is form-based (support.hp.com/us-en/check-warranty)
with no JSON API, and the partner API requires an HP relationship. The
connector therefore exists in the registry (so brand detection routes HP
assets somewhere sensible) but always reports "not available" and steers the
user to the paste-text path (the AI extractor) instead of failing silently.
"""

from __future__ import annotations

from app.integrations.warranty_base import HP, WARRANTY_LOOKUPS, WarrantyResult


class HpWarrantyConnector:
    provider = HP

    def lookup(self, serial: str, settings: dict) -> WarrantyResult:
        result = WarrantyResult(source="hp_manual")
        result.warnings.append(
            "HP has no public warranty API; use the 'Paste details' option with "
            "the vendor's warranty page text instead."
        )
        return result

    def test_connection(self, settings: dict) -> tuple[bool, str]:
        return False, "HP has no public warranty API to test."


WARRANTY_LOOKUPS[HpWarrantyConnector.provider] = HpWarrantyConnector()
