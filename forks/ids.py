"""Session ids are the app's (docs/features/provider-interface.md rule 6): a 36-character UUID for every
provider, whatever the tool's own id looks like (session.native_session_id)."""
import re

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def is_session_id(s):
    return isinstance(s, str) and UUID_RE.match(s) is not None
