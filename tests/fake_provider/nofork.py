"""A sibling of the fake provider without `prefix_fork` / `lean_fork` (Rule 5, Acceptance 7).
Its data directory is `$FAKE_PROVIDER_DIR/nofork_data`."""
from tests.fake_provider import FakeProvider


class NoForkProvider(FakeProvider):
    key = "fake_nofork"
    label = "Fake CLI (no fork)"
    capabilities = frozenset({"headless"})
    adapter_module = "tests.fake_provider.nofork"
    subdir = "nofork_data"


PROVIDER = NoForkProvider()
