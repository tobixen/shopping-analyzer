"""Tests for collecting the receipt ids (workflows/collector.py)."""

import pytest

from workflows import collector


@pytest.fixture
def serve_pages(monkeypatch):
    """Serve these ticket pages, with the discovery log not yet printed."""
    monkeypatch.setattr(
        collector.collect_all_receipt_ids, "_logged_list_discovery", False, raising=False
    )

    def serve(*pages):
        monkeypatch.setattr(
            collector,
            "get_tickets_page",
            lambda session, page: {
                "items": pages[page - 1],
                "totalCount": len(pages),
                "size": 1,
            },
        )

    return serve


def test_ids_of_receipts_with_html_are_collected_from_all_pages(serve_pages):
    serve_pages(
        [{"id": "a", "isHtml": True}, {"id": "b", "isHtml": False}],
        [{"ticket": {"id": "c", "isHtml": True}}],
    )
    assert collector.collect_all_receipt_ids(session=None) == ["a", "c"]


def test_unknown_list_fields_are_logged_for_the_first_ticket_only(serve_pages, capsys):
    serve_pages(
        [{"id": "a", "isHtml": True, "first": 1}, {"id": "b", "isHtml": True, "second": 2}],
        [{"id": "c", "isHtml": True, "third": 3}],
    )
    collector.collect_all_receipt_ids(session=None)
    collector.collect_all_receipt_ids(session=None)

    out = capsys.readouterr().out
    assert out.count("API discovery") == 1
    assert "['first']" in out
    assert "second" not in out and "third" not in out


def test_known_list_fields_are_not_logged(serve_pages, capsys):
    serve_pages([{"id": "a", "isHtml": True, "date": "", "totalAmount": 1, "store": {}}])
    collector.collect_all_receipt_ids(session=None)
    assert "API discovery" not in capsys.readouterr().out
