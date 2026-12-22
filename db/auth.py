"""Web user accounts and session persistence repository."""

from __future__ import annotations

import secrets
import time

from db.base import hash_password, verify_password


class AuthMixin:
    def upsert_user(
        self, username: str, athlete_id: str, password: str, is_admin: bool = False
    ) -> None:
        uname = username.strip().lower()
        pw_hash = hash_password(password)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO users (username, athlete_id, password_hash, is_admin, updated_at)
                VALUES (?,?,?,?,CURRENT_TIMESTAMP)
                ON CONFLICT(username) DO UPDATE SET
                    athlete_id=excluded.athlete_id,
                    password_hash=excluded.password_hash,
                    is_admin=excluded.is_admin,
                    updated_at=CURRENT_TIMESTAMP
                """,
                (uname, athlete_id, pw_hash, int(is_admin)),
            )

    def get_user(self, username: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE username = ?", (username.strip().lower(),)
            ).fetchone()
        return dict(row) if row else None

    def list_users(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT username, athlete_id, is_admin FROM users ORDER BY username ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def authenticate_user(self, username: str, password: str) -> dict | None:
        user = self.get_user(username)
        if not user:
            return None
        if verify_password(password, user["password_hash"]):
            return user
        return None

    def create_session(self, username: str, ttl_days: int = 30) -> str:
        token = secrets.token_urlsafe(32)
        exp = int(time.time()) + ttl_days * 86400
        with self.connect() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE expires_at < ?", (int(time.time()),)
            )
            conn.execute(
                "INSERT INTO sessions (session_token, username, expires_at) VALUES (?,?,?)",
                (token, username.strip().lower(), exp),
            )
        return token

    def get_session_user(self, session_token: str) -> dict | None:
        if not session_token:
            return None
        now = int(time.time())
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT u.username, u.athlete_id, u.is_admin
                FROM sessions s
                JOIN users u ON u.username = s.username
                WHERE s.session_token = ? AND s.expires_at > ?
                """,
                (session_token, now),
            ).fetchone()
        if not row:
            return None
        return {
            "username": row["username"],
            "athlete_id": row["athlete_id"],
            "is_admin": bool(row["is_admin"]),
        }

    def delete_session(self, session_token: str) -> None:
        if not session_token:
            return
        with self.connect() as conn:
            conn.execute("DELETE FROM sessions WHERE session_token = ?", (session_token,))

    def delete_user_sessions(self, username: str, except_token: str = "") -> None:
        """Invalidate all sessions for a user (e.g. after password change)."""
        uname = username.strip().lower()
        with self.connect() as conn:
            if except_token:
                conn.execute(
                    "DELETE FROM sessions WHERE username = ? AND session_token != ?",
                    (uname, except_token),
                )
            else:
                conn.execute("DELETE FROM sessions WHERE username = ?", (uname,))
