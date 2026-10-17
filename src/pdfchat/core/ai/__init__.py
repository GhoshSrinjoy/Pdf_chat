"""Model providers and prompts. Phase 2 grows this into the multi-provider chat layer."""


class AIError(Exception):
    """A model provider could not produce an answer; the message is shown to the user."""
