"""Web Push (VAPID) manager: keypair persisted in the data dir, subscriptions in the DB."""

from __future__ import annotations

import base64
import json
import logging
from pathlib import Path

log = logging.getLogger("runcoach.push")


class WebPushManager:
    def __init__(self, db, data_dir: Path, contact: str = "mailto:admin@example.com"):
        self.db = db
        self.key_path = Path(data_dir) / "vapid_private.pem"
        self.contact = contact
        self._ensure_keys()

    def _ensure_keys(self) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        if not self.key_path.exists():
            key = ec.generate_private_key(ec.SECP256R1())
            pem = key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
            self.key_path.write_bytes(pem)
            self.key_path.chmod(0o600)
        key = serialization.load_pem_private_key(self.key_path.read_bytes(), password=None)
        pub = key.public_key().public_bytes(
            serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint
        )
        self.public_key_b64url = base64.urlsafe_b64encode(pub).rstrip(b"=").decode()

    def send(self, athlete_id: str, title: str, body: str, url: str = "/") -> int:
        try:
            from pywebpush import WebPushException, webpush
        except ImportError:
            log.warning("pywebpush not installed; push disabled")
            return 0
        sent = 0
        for sub in self.db.list_push_subscriptions(athlete_id):
            try:
                webpush(
                    subscription_info=sub,
                    data=json.dumps({"title": title, "body": body, "url": url}),
                    vapid_private_key=str(self.key_path),
                    vapid_claims={"sub": self.contact},
                    timeout=10,
                )
                sent += 1
            except WebPushException as e:  # expired subscription -> drop it
                status = getattr(getattr(e, "response", None), "status_code", None)
                if status in (404, 410):
                    self.db.delete_push_subscription(sub.get("endpoint", ""))
                log.warning("push failed: %s", e)
            except Exception as e:
                log.warning("push failed: %s", e)
        return sent
