"""The retired address book cannot be listed, altered or used to store new data."""

import pytest


@pytest.mark.parametrize("base", ["/api/addresses", "/skin/api/addresses"])
def test_address_book_routes_are_gone(client, base):
    assert client.get(base).status_code == 404
    assert client.post(base, json={}).status_code == 404
    assert client.put(f"{base}/old", json={}).status_code == 404
    assert client.delete(f"{base}/old").status_code == 404
