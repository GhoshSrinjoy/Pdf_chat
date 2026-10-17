"""Engine exceptions. They are pickled across the process boundary, so keep them simple."""


class EngineError(Exception):
    """Base class for everything a document engine raises on purpose."""


class DocumentOpenError(EngineError):
    """The file is missing, unreadable, or not a PDF."""


class PasswordRequired(EngineError):
    """The document is encrypted and no password was given."""


class InvalidPassword(PasswordRequired):
    """The password given for an encrypted document was wrong."""


class EngineCrashed(EngineError):
    """The engine process exited while a request was waiting for it."""
