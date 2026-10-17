"""Small helpers shared by several test modules."""


def ink(data: bytes) -> float:
    """Fraction of RGB channel bytes that aren't white: a cheap "is anything drawn" check."""
    return 1 - data.count(255) / len(data)
