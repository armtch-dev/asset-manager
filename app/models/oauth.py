"""OAuth 2.1 authorization-server tables backing the /mcp connector.

The app is its own authorization server (single container, no external IdP), so
these three tables hold everything an OAuth client needs: who registered
(``oauth_client``), the short-lived authorization codes handed out at the
consent screen (``oauth_code``), and the issued access/refresh pairs
(``oauth_token``).

Only *public* clients exist here — claude.ai and Claude Desktop cannot keep a
secret, so there is no ``client_secret`` column and PKCE (S256) is mandatory
instead. Nothing is stored in the clear: codes and tokens are kept as SHA-256
hashes exactly like ``ApiToken.token_hash``, so a database dump grants nobody
access.

``client_id`` on ``oauth_code``/``oauth_token`` is the *primary key* of
``oauth_client``, not the public random ``oauth_client.client_id`` string.
"""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, utcnow


class OAuthClient(Base):
    """A dynamically-registered (RFC 7591) public OAuth client."""

    __tablename__ = "oauth_client"

    id: Mapped[int] = mapped_column(primary_key=True)
    #: Public identifier handed to the client; random urlsafe, never a secret.
    client_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_name: Mapped[str] = mapped_column(String(200))
    #: JSON list of exact redirect URIs; a code is only ever sent to one of these.
    redirect_uris: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OAuthCode(Base):
    """One authorization code: single-use, 5 minutes, bound to a PKCE challenge."""

    __tablename__ = "oauth_code"

    id: Mapped[int] = mapped_column(primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("oauth_client.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    scope: Mapped[str] = mapped_column(String(50), default="write")
    #: The S256 challenge; the token endpoint recomputes it from the verifier.
    code_challenge: Mapped[str] = mapped_column(String(128))
    #: Echoed back at the token endpoint and compared byte for byte.
    redirect_uri: Mapped[str] = mapped_column(String(500))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    used: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    client: Mapped[OAuthClient] = relationship()


class OAuthToken(Base):
    """An issued access/refresh pair.

    Refreshing rotates: the presented row is revoked and a fresh row is written
    for the same (client, user) — which is what "a grant" means here, so a
    replayed refresh token can revoke every row of the grant at once.
    """

    __tablename__ = "oauth_token"

    id: Mapped[int] = mapped_column(primary_key=True)
    access_token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    refresh_token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    client_id: Mapped[int] = mapped_column(ForeignKey("oauth_client.id"), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user.id"), index=True)
    scope: Mapped[str] = mapped_column(String(50), default="write")
    access_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    refresh_expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    client: Mapped[OAuthClient] = relationship()
