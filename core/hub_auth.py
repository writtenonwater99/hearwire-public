"""Use the same digest comparison for device and relay authentication."""
import hmac


def match(entries, digest):
    result = None
    for key, entry in entries.items():
        if hmac.compare_digest(digest, key):
            result = entry
    return result
