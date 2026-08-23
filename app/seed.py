import logging
import secrets

from argon2 import PasswordHasher
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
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
        password = secrets.token_urlsafe(12)
        db.add(User(email=email, password_hash=hasher.hash(password), role="admin"))
        # Shown exactly once: the plaintext is never stored (only the argon2
        # hash above). Logged at WARNING to stdout so it stands out in
        # `docker compose logs app` on a fresh deployment.
        logger.warning(
            "\n"
            "============================================================\n"
            "  FIRST-RUN ADMIN ACCOUNT CREATED\n"
            "  --------------------------------------------------------\n"
            "  email:    %s\n"
            "  password: %s\n"
            "  --------------------------------------------------------\n"
            "  This one-time password is shown ONCE and is not stored\n"
            "  anywhere. Change it after signing in at /account\n"
            "============================================================",
            email,
            password,
        )

    # With WEB_WORKERS>1 on a fresh volume several workers run this lifespan
    # step at once; the check-then-insert above is not atomic, so the losers
    # hit the unique constraints on Category.name / User.email. That is the
    # race resolving correctly — roll back and let the winner's data stand.
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        logger.info("Seeding already completed by another worker; keeping its data.")
