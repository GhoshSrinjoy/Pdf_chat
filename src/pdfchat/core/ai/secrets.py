"""API keys, kept in the operating system's keychain rather than in settings files."""

import logging

import keyring
from keyring.backends.fail import Keyring as NoKeyring
from keyring.errors import PasswordDeleteError

log = logging.getLogger(__name__)

SERVICE = "pdfchat"


class KeyStoreError(Exception):
    """A key couldn't be saved or removed; the message is shown to the user."""


class KeyStore:
    """One API key per provider id, in Keychain, Credential Manager or the Secret Service.

    ``backend`` is any object with keyring's ``get_password``, ``set_password`` and
    ``delete_password``; by default keyring picks the platform's. Reads return ``None`` when
    no keychain works, writes raise :class:`KeyStoreError`.
    """

    def __init__(self, backend: object | None = None, *, service: str = SERVICE) -> None:
        self.service = service
        self._backend = backend

    def get(self, provider_id: str) -> str | None:
        try:
            return self._keyring().get_password(self.service, provider_id) or None
        except Exception:  # no usable backend, or a locked or broken keychain
            log.warning("Can't read the %s key from the keychain", provider_id, exc_info=True)
            return None

    def set(self, provider_id: str, key: str) -> None:
        try:
            self._keyring().set_password(self.service, provider_id, key)
        except Exception as exc:
            raise KeyStoreError(f"Couldn't save the key in the system keychain: {exc}") from exc

    def delete(self, provider_id: str) -> None:
        try:
            self._keyring().delete_password(self.service, provider_id)
        except PasswordDeleteError:
            pass  # nothing was stored
        except Exception as exc:
            raise KeyStoreError(f"Couldn't remove the key from the system keychain: {exc}") from exc

    def available(self) -> bool:
        """Whether a working keychain exists, so keys can be saved."""
        try:
            return not isinstance(self._keyring(), NoKeyring)
        except Exception:
            return False

    def _keyring(self):
        if self._backend is None:
            self._backend = keyring.get_keyring()
        return self._backend
