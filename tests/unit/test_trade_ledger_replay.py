"""Ledger replay must not turn cancelled orders into positions."""

from services.trade_ledger import compute_realized_pnl_for_group


def _buy(order_id, qty, price, status="filled", **extra):
    doc = {
        "order_id": order_id,
        "side": "BUY",
        "action": "buy",
        "filled_size": qty,
        "filled_price": price,
        "status": status,
        "timestamp": 1,
    }
    doc.update(extra)
    return doc


def test_cancelled_order_with_size_adds_no_position():
    """A cancelled order carries size (ordered qty) next to filled_size 0."""
    trades = [
        _buy("o1", 0, 0, status="cancelled", size=1700, filled_price=0.0),
        _buy("o2", 1000, 30.0),
    ]
    result = compute_realized_pnl_for_group(trades)
    assert result["net_quantity"] == 1000
    assert result["avg_cost"] == 30.0


def test_legacy_row_without_fill_fields_still_counts():
    trades = [
        {"order_id": "old", "side": "BUY", "quantity": 500, "price": 10.0, "timestamp": 1},
    ]
    assert compute_realized_pnl_for_group(trades)["net_quantity"] == 500


def test_rejected_order_with_size_adds_no_position():
    trades = [_buy("o1", 0, 0, status="rejected", size=800)]
    assert compute_realized_pnl_for_group(trades)["net_quantity"] == 0


def test_partial_fill_uses_filled_size():
    trades = [_buy("o1", 300, 10.0, status="partial_filled", size=1000)]
    assert compute_realized_pnl_for_group(trades)["net_quantity"] == 300
