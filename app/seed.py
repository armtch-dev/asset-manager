import logging
import secrets

from argon2 import PasswordHasher
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.constants import DEFAULT_CATEGORIES
from app.models import Category, User

logger = logging.getLogger(__name__)
hasher = PasswordHasher()


def seed_defaults(db: Session) -> None:
    """Idempotent startup seeding: default categories and a first admin user."""
    if db.scalar(select(Category.id).limit(1)) is None:
        for name, is_computer in DEFAULT_CATEGORIES:
            db.add(Category(name=name, is_computer=is_computer))
        logger.info("Seeded default asset categories")

    if db.scalar(select(User.id).limit(1)) is None:
        settings = get_settings()
        email = settings.admin_email or "admin@localhost"
        password = settings.admin_password
        if not password:
            password = secrets.token_urlsafe(12)
            logger.warning(
                "No users exist and ADMIN_PASSWORD not set. "
                "Created initial admin %s with one-time password: %s",
                email,
                password,
            )
        else:
            logger.info("Created initial admin user %s", email)
        db.add(User(email=email, password_hash=hasher.hash(password), role="admin"))

    db.commit()
