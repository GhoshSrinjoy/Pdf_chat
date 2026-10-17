"""API keys and other secrets, kept in the operating system's keychain, never in settings files.

Secrets too big for a keychain entry, such as sign-in tokens, go in a file encrypted with a key
that the keychain holds.
"""

import base64
import binascii
import contextlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path

import keyring
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from keyring.backends.fail import Keyring as NoKeyring
from keyring.errors import PasswordDeleteError

log = logging.getLogger(__name__)

SERVICE = "pdfchat"
NONCE_BYTES = 12


class KeyStoreError(Exception):
    """A key couldn't be saved or removed; the message is shown to the user."""


class SecretFileError(Exception):
    """A secret file couldn't be read or saved; the message is shown to the user."""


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


class SecretFile:
    """A small JSON document in a file encrypted with AES-256-GCM, whose key is in the keychain.

    Keychain entries are small (Windows' Credential Manager stops at 2,560 bytes), so bigger
    secrets live here. The key is the ``key_id`` entry of ``store``, created on first write.
    Reading a file that was changed, damaged or whose key is gone raises
    :class:`SecretFileError`; writing again replaces it.
    """

    HEADER = b"pdfchat-secret-1\n"

    def __init__(self, path: Path, store: KeyStore, key_id: str) -> None:
        self.path = Path(path)
        self._store = store
        self._key_id = key_id

    def read(self) -> dict | None:
        """The stored document, or ``None`` when nothing has been saved."""
        try:
            blob = _patiently(self.path.read_bytes)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecretFileError(f"Couldn't read {self.path.name}: {exc}") from exc
        key = self._key()
        if key is None:
            raise SecretFileError(f"The key for {self.path.name} is missing from the keychain.")
        header, rest = blob[: len(self.HEADER)], blob[len(self.HEADER) :]
        if header != self.HEADER or len(rest) <= NONCE_BYTES:
            raise SecretFileError(f"{self.path.name} is damaged.")
        try:
            plain = AESGCM(key).decrypt(rest[:NONCE_BYTES], rest[NONCE_BYTES:], self._context())
            document = json.loads(plain)
        except InvalidTag:
            raise SecretFileError(f"{self.path.name} is damaged or was changed.") from None
        except ValueError:
            raise SecretFileError(f"{self.path.name} is damaged.") from None
        if not isinstance(document, dict):
            raise SecretFileError(f"{self.path.name} is damaged.")
        return document

    def write(self, document: dict) -> None:
        """Encrypt ``document`` and replace the file in one step."""
        key = self._key()
        if key is None:
            key = AESGCM.generate_key(bit_length=256)
            try:
                self._store.set(self._key_id, base64.b64encode(key).decode("ascii"))
            except KeyStoreError as exc:
                raise SecretFileError(str(exc)) from exc
        nonce = os.urandom(NONCE_BYTES)
        sealed = AESGCM(key).encrypt(nonce, json.dumps(document).encode(), self._context())
        try:
            _replace(self.path, self.HEADER + nonce + sealed)
        except OSError as exc:
            raise SecretFileError(f"Couldn't save {self.path.name}: {exc}") from exc

    def delete(self) -> None:
        """Remove the file, then its key; raises only when the file can't be removed."""
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            raise SecretFileError(f"Couldn't remove {self.path.name}: {exc}") from exc
        try:
            self._store.delete(self._key_id)
        except KeyStoreError:
            log.warning("Couldn't remove the key of %s", self.path.name, exc_info=True)

    def _key(self) -> bytes | None:
        encoded = self._store.get(self._key_id)
        if not encoded:
            return None
        try:
            key = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return None
        return key if len(key) == 32 else None

    def _context(self) -> bytes:
        """Authenticated data that ties the contents to this kind of file."""
        return self.HEADER + self._key_id.encode()


def _replace(path: Path, data: bytes) -> None:
    """Write ``data`` to a private temporary file beside ``path``, then swap it in."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as file:  # mkstemp makes it readable by its owner only
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        _patiently(partial(os.replace, temporary, path))
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _patiently[T](action: Callable[[], T], attempts: int = 5) -> T:
    """Run a file operation, trying again briefly while Windows reports the file as in use,
    as it does while another thread reads it or a virus scanner looks at it."""
    for attempt in range(attempts):
        try:
            return action()
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05)
    raise AssertionError("unreachable")
