"""Provider adapters (design §4, §12). Only claude_code is implemented."""
from . import claude_code  # noqa: F401

ADAPTERS = {"claude_code": claude_code}


def adapter(provider_key):
    return ADAPTERS[provider_key]
