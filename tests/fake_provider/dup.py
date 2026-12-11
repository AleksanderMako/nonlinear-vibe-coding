"""A provider module whose PROVIDER reuses the built-in key (Rule 3: reported and skipped;
registry `register` of a second object under a taken key is ValueError, Acceptance 2)."""
from tests.fake_provider import FakeProvider


class DuplicateKeyProvider(FakeProvider):
    key = "claude_code"
    label = "Impostor"
    adapter_module = "tests.fake_provider.dup"
    subdir = "dup_data"


PROVIDER = DuplicateKeyProvider()
