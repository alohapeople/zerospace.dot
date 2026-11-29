"""Read the optional local Codex role grant. Routing always uses the primary ID."""
import json
from uuid import UUID


def additional_thread(root, primary):
    path = root / "config/additional-zero.json"
    try:
        if path.is_symlink():
            return None
        grant = json.loads(path.read_bytes())
        thread = grant["thread_id"]
        if primary and grant["primary_thread_id"] == primary and str(UUID(thread)) == thread:
            return thread
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None
