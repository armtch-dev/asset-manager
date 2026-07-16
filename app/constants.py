ASSET_STATUSES = ("in_stock", "assigned", "in_repair", "retired", "disposed", "lost")
ASSET_CONDITIONS = ("new", "good", "fair", "poor")
CONTRACT_TYPES = ("full_time", "part_time", "contractor", "co_op")
BILLING_CYCLES = ("monthly", "yearly", "one_time")
LICENSE_MODELS = ("per_user", "per_license")
LICENSE_STATUSES = ("active", "cancelled", "expired")
ROLES = ("admin", "viewer")
SOURCES = ("manual", "jumpcloud", "intune")
ATTACHMENT_ENTITIES = ("asset", "license")
DOC_TYPES = ("photo", "invoice", "agreement", "other")

DEFAULT_CATEGORIES = (
    ("Laptop", True),
    ("Desktop", True),
    ("Monitor", False),
    ("Dock", False),
    ("Mobile Phone", False),
    ("Accessories", False),
    ("IT Infrastructure", False),
)

CONTRACT_TYPE_LABELS = {
    "full_time": "Full Time",
    "part_time": "Part Time",
    "contractor": "Contractor",
    "co_op": "Co-op",
}
