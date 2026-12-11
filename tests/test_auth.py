import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.db.models import User
from app.services.auth import hash_password


@pytest.fixture
def cleanup_users(db: Session):
    """Clean up users table after each test."""
    yield
    db.query(User).delete()
    db.commit()


class TestRegister:
    def test_register_success(self, client: TestClient, db: Session, cleanup_users):
        """Test successful user registration."""
        response = client.post(
            "/auth/register",
            json={"username": "testuser", "password": "securepassword123"},
        )
        assert response.status_code == status.HTTP_201_CREATED
        data = response.json()
        assert data["username"] == "testuser"
        assert data["is_active"] is True
        assert "id" in data
        assert "password" not in data  # Password never returned
        
    def test_register_username_too_short(self, client: TestClient):
        """Test registration with username too short."""
        response = client.post(
            "/auth/register",
            json={"username": "ab", "password": "securepassword123"},
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        
    def test_register_password_too_short(self, client: TestClient):
        """Test registration with password too short."""
        response = client.post(
            "/auth/register",
            json={"username": "testuser", "password": "short"},
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        
    def test_register_duplicate_username(self, client: TestClient, db: Session):
        """Test registration with duplicate username."""
        # Create first user
        user = User(username="testuser", hashed_password=hash_password("password123"))
        db.add(user)
        db.commit()
        
        # Try to create duplicate
        response = client.post(
            "/auth/register",
            json={"username": "testuser", "password": "securepassword123"},
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already exists" in response.json()["detail"]


class TestLogin:
    def test_login_success(self, client: TestClient, db: Session, cleanup_users):
        """Test successful login."""
        # Register user
        client.post(
            "/auth/register",
            json={"username": "testuser", "password": "securepassword123"},
        )
        
        # Login
        response = client.post(
            "/auth/login",
            json={"username": "testuser", "password": "securepassword123"},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert "access_token" in data
        assert data["token_type"] == "bearer"
        assert data["expires_in"] > 0
        
    def test_login_invalid_username(self, client: TestClient):
        """Test login with invalid username."""
        response = client.post(
            "/auth/login",
            json={"username": "nonexistent", "password": "password123"},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.json()["detail"] == "Invalid credentials"
        
    def test_login_invalid_password(self, client: TestClient, db: Session):
        """Test login with invalid password."""
        # Register user
        user = User(username="testuser", hashed_password=hash_password("correctpassword"))
        db.add(user)
        db.commit()
        
        # Try login with wrong password
        response = client.post(
            "/auth/login",
            json={"username": "testuser", "password": "wrongpassword"},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.json()["detail"] == "Invalid credentials"
        
    def test_login_inactive_user(self, client: TestClient, db: Session):
        """Test login with inactive user."""
        # Create inactive user
        user = User(
            username="testuser",
            hashed_password=hash_password("password123"),
            is_active=False,
        )
        db.add(user)
        db.commit()
        
        # Try login
        response = client.post(
            "/auth/login",
            json={"username": "testuser", "password": "password123"},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestGetCurrentUser:
    def test_get_current_user_success(self, client: TestClient, db: Session, cleanup_users):
        """Test getting current user info."""
        # Register and login
        register_resp = client.post(
            "/auth/register",
            json={"username": "testuser", "password": "securepassword123"},
        )
        user_id = register_resp.json()["id"]
        
        login_resp = client.post(
            "/auth/login",
            json={"username": "testuser", "password": "securepassword123"},
        )
        token = login_resp.json()["access_token"]
        
        # Get current user
        response = client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["id"] == user_id
        assert data["username"] == "testuser"
        assert "password" not in data
        
    def test_get_current_user_no_token(self, client: TestClient):
        """Test getting current user without token."""
        response = client.get("/auth/me")
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        
    def test_get_current_user_invalid_token(self, client: TestClient):
        """Test getting current user with invalid token."""
        response = client.get(
            "/auth/me",
            headers={"Authorization": "Bearer invalid_token"},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestRefresh:
    @staticmethod
    def _login(client: TestClient, db: Session, is_active: bool = True) -> dict:
        user = User(
            username="refreshuser",
            hashed_password=hash_password("password123"),
        )
        db.add(user)
        db.commit()
        response = client.post(
            "/auth/login",
            json={"username": "refreshuser", "password": "password123"},
        )
        assert response.status_code == status.HTTP_200_OK
        if not is_active:
            user.is_active = False
            db.commit()
        return response.json()

    @staticmethod
    def _refresh(client: TestClient, refresh_token: str):
        return client.post("/auth/refresh", json={"refresh_token": refresh_token})

    def test_refresh_returns_new_token_pair(self, client: TestClient, db: Session):
        tokens = self._login(client, db)

        response = self._refresh(client, tokens["refresh_token"])

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["refresh_token"] != tokens["refresh_token"]
        assert data["token_type"] == "bearer"
        me = client.get("/auth/me", headers={"Authorization": f"Bearer {data['access_token']}"})
        assert me.status_code == status.HTTP_200_OK
        assert me.json()["username"] == "refreshuser"

    def test_rotated_token_can_be_used_again(self, client: TestClient, db: Session):
        tokens = self._login(client, db)

        first = self._refresh(client, tokens["refresh_token"]).json()
        second = self._refresh(client, first["refresh_token"])

        assert second.status_code == status.HTTP_200_OK

    def test_old_refresh_token_is_rejected_after_rotation(self, client: TestClient, db: Session):
        tokens = self._login(client, db)
        assert self._refresh(client, tokens["refresh_token"]).status_code == status.HTTP_200_OK

        response = self._refresh(client, tokens["refresh_token"])

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_reusing_rotated_token_revokes_all_sessions(self, client: TestClient, db: Session):
        tokens = self._login(client, db)
        rotated = self._refresh(client, tokens["refresh_token"]).json()

        # Replay of the old token (e.g. stolen) must also kill the newer one.
        assert self._refresh(client, tokens["refresh_token"]).status_code == status.HTTP_401_UNAUTHORIZED
        assert self._refresh(client, rotated["refresh_token"]).status_code == status.HTTP_401_UNAUTHORIZED

    def test_access_token_is_rejected_as_refresh_token(self, client: TestClient, db: Session):
        tokens = self._login(client, db)

        response = self._refresh(client, tokens["access_token"])

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_refresh_token_is_rejected_as_access_token(self, client: TestClient, db: Session):
        tokens = self._login(client, db)

        response = client.get(
            "/auth/me",
            headers={"Authorization": f"Bearer {tokens['refresh_token']}"},
        )

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_unregistered_refresh_token_is_rejected(self, client: TestClient, db: Session):
        """Tokens without a stored jti (e.g. issued before rotation existed) are rejected."""
        from datetime import datetime, timedelta, timezone

        import jwt

        from app.core.config import settings

        self._login(client, db)
        user = db.query(User).filter(User.username == "refreshuser").one()
        legacy_token = jwt.encode(
            {
                "sub": str(user.id),
                "type": "refresh",
                "exp": datetime.now(timezone.utc) + timedelta(days=1),
            },
            settings.secret_key,
            algorithm=settings.algorithm,
        )

        response = self._refresh(client, legacy_token)

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_refresh_rejected_for_inactive_user(self, client: TestClient, db: Session):
        tokens = self._login(client, db, is_active=False)

        response = self._refresh(client, tokens["refresh_token"])

        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_invalid_refresh_token_is_rejected(self, client: TestClient):
        response = self._refresh(client, "not-a-jwt")

        assert response.status_code == status.HTTP_401_UNAUTHORIZED


class TestPasswordLimits:
    """bcrypt only accepts up to 72 bytes; the API must answer 422/401, never 500."""

    def test_register_accepts_72_byte_password(self, client: TestClient):
        response = client.post(
            "/auth/register",
            json={"username": "maxlen", "password": "a" * 72},
        )
        assert response.status_code == status.HTTP_201_CREATED

        login = client.post("/auth/login", json={"username": "maxlen", "password": "a" * 72})
        assert login.status_code == status.HTTP_200_OK

    def test_register_rejects_password_over_72_bytes(self, client: TestClient):
        response = client.post(
            "/auth/register",
            json={"username": "toolong", "password": "a" * 73},
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    def test_register_counts_bytes_not_characters(self, client: TestClient):
        # 40 characters, 80 bytes in UTF-8.
        response = client.post(
            "/auth/register",
            json={"username": "acentos", "password": "ç" * 40},
        )
        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    def test_login_with_oversized_password_returns_401(self, client: TestClient, db: Session):
        db.add(User(username="normaluser", hashed_password=hash_password("password123")))
        db.commit()

        response = client.post(
            "/auth/login",
            json={"username": "normaluser", "password": "a" * 100},
        )
        assert response.status_code == status.HTTP_401_UNAUTHORIZED

    def test_login_accepts_hash_created_by_passlib(self, client: TestClient, db: Session):
        """Hashes stored before passlib was removed must keep working."""
        passlib_hash = "$2b$12$PsYRTgBEmJz4.UXaHCRelO9i071hh.fwx8iMbGyOklIV6l8E1QFZW"
        db.add(User(username="legacyuser", hashed_password=passlib_hash))
        db.commit()

        ok = client.post("/auth/login", json={"username": "legacyuser", "password": "senha-legada-123"})
        wrong = client.post("/auth/login", json={"username": "legacyuser", "password": "outra-senha-123"})

        assert ok.status_code == status.HTTP_200_OK
        assert wrong.status_code == status.HTTP_401_UNAUTHORIZED
