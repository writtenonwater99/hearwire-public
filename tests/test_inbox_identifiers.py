"""Inbox routing validates identifiers before a registry lookup or machine command."""
from types import SimpleNamespace

import pytest

import inbox_api


@pytest.mark.parametrize("field", ["origin", "thread"])
@pytest.mark.parametrize("value", [None, "", "two words", "x" * 201])
@pytest.mark.parametrize("action", ["reply", "lines", "seen", "pin", "snooze", "settle"])
def test_invalid_identifier_rejected_before_lookup(field, value, action):
    request = dict(origin="laptop", thread="local:123")
    request[field] = value
    handler = SimpleNamespace(hub=SimpleNamespace(inbox=object()))
    path = "/v1/inbox/" + action
    with pytest.raises(ValueError, match="expected origin and thread"):
        if action in ("reply", "lines"):
            inbox_api.get(handler, path, request)
        else:
            inbox_api.post(handler, path, request)
