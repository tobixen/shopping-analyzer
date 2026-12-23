"""Tests for reading one receipt from the ticket API (api/lidl_client.py)."""

import pytest

from api.lidl_client import get_receipt_details_and_html

HTML = (
    '<span class="purchase_list"><span class="article" data-art-id="1"'
    ' data-art-description="Brot" data-unit-price="2,00">Brot    2,00 A</span></span>'
)


class FakeResponse:
    def __init__(self, data):
        self.data = data

    def raise_for_status(self):
        pass

    def json(self):
        return self.data


class FakeSession:
    """Answers every request with the same data, without any network."""

    def __init__(self, data):
        self.data = data

    def get(self, url, timeout=None):
        return FakeResponse(self.data)


def ticket(**fields):
    return {
        "id": "r1",
        "date": "2026-01-02T17:31:13",
        "totalAmount": 2.0,
        "store": {"id": "S1", "name": "Lidl Teststadt"},
        "htmlPrintedReceipt": HTML,
        **fields,
    }


def fetch(data):
    return get_receipt_details_and_html(FakeSession(data), "r1")


def test_store_details_keep_the_known_fields_that_are_set():
    store = {
        "id": "S1",
        "name": "Lidl Teststadt",
        "address": "Teststr. 1",
        "postalCode": "00000",
        "locality": None,
        "schemaVersion": 3,
    }
    result = fetch({"ticket": ticket(store=store)})
    assert result["store"] == "Lidl Teststadt"
    assert result["store_details"] == {
        "id": "S1",
        "name": "Lidl Teststadt",
        "address": "Teststr. 1",
        "postalCode": "00000",
    }


def test_store_given_as_a_name_only():
    result = fetch({"ticket": ticket(store="Lidl Teststadt")})
    assert result["store"] == "Lidl Teststadt"
    assert result["store_details"] == {"name": "Lidl Teststadt"}


@pytest.mark.parametrize("store", [None, "", {}])
def test_unknown_store_gives_no_store_details(store):
    result = fetch({"ticket": ticket(store=store)})
    assert result["store"] == "Unknown"
    assert "store_details" not in result


def test_codes_keep_the_known_fields():
    codes = [
        {"code": "123", "format": "CODE_128", "codeType": "ReturnInfo", "extra": 1},
        {"code": "456"},
    ]
    result = fetch({"ticket": ticket(codes=codes, languageCode="de", storeNumber=0)})
    assert result["codes"] == [
        {"code": "123", "format": "CODE_128", "codeType": "ReturnInfo"},
        {"code": "456"},
    ]
    assert result["language_code"] == "de"
    assert result["store_number"] == 0


def test_optional_fields_are_left_out_when_empty():
    result = fetch({"ticket": ticket(codes=[]), "coupons": [], "returnTickets": []})
    optional = {"codes", "language_code", "store_number", "coupons", "return_tickets"}
    assert not optional & set(result)


def test_coupons_and_return_tickets_are_stored_without_a_discovery_log(capsys):
    result = fetch({
        "ticket": ticket(),
        "coupons": [{"title": "10 %"}],
        "returnTickets": [{"id": "r2"}],
    })
    assert result["coupons"] == [{"title": "10 %"}]
    assert result["return_tickets"] == [{"id": "r2"}]
    assert "API discovery" not in capsys.readouterr().out


def test_unknown_fields_are_logged(capsys):
    fetch({"ticket": ticket(loyalty="x" * 300), "banner": 1, "coupons": []})
    out = capsys.readouterr().out
    assert "extra fields: ['loyalty']" in out
    assert "x" * 199 + "…" in out
    assert "x" * 200 not in out
    assert "outer response keys: ['banner']" in out


def test_coupons_inside_the_ticket_are_logged_as_they_are_not_read(capsys):
    fetch({"ticket": ticket(coupons=[{"title": "10 %"}])})
    assert "extra fields: ['coupons']" in capsys.readouterr().out
