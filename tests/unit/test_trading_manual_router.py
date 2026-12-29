from bson import ObjectId

from routers import trading_manual


class _InsertResult:
    def __init__(self, inserted_id=None):
        self.inserted_id = inserted_id or ObjectId()


class _Collection:
    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def find_one(self, query=None):
        for doc in self.docs:
            if self._matches(doc, query or {}):
                return dict(doc)
        return None

    def insert_one(self, doc):
        self.docs.append(dict(doc))
        return _InsertResult()

    def _matches(self, doc, query):
        for key, expected in query.items():
            if doc.get(key) != expected:
                return False
        return True


def test_manual_create_signal_requires_explicit_account(monkeypatch):
    monkeypatch.setattr(
        trading_manual,
        "get_db_collections",
        lambda: {
            "trade_signals": _Collection(),
            "securities_accounts": _Collection(),
        },
    )

    try:
        trading_manual.manual_create_signal(
            {"symbol": "000001.SZ", "action": "buy", "size": 100},
            current_user={"id": "user-1"},
        )
    except trading_manual.HTTPException as exc:
        assert exc.status_code == 400
        assert "证券账户" in exc.detail
    else:
        raise AssertionError("expected manual create to require securities_account_id")


def test_manual_create_signal_uses_selected_account(monkeypatch):
    account_a = ObjectId()
    account_b = ObjectId()
    signals = _Collection()
    accounts = _Collection(
        [
            {
                "_id": account_a,
                "user_id": "user-1",
                "broker": "BrokerA",
                "account_id": "A123",
            },
            {
                "_id": account_b,
                "user_id": "user-1",
                "broker": "BrokerB",
                "account_id": "B456",
            },
        ]
    )
    monkeypatch.setattr(
        trading_manual,
        "get_db_collections",
        lambda: {
            "trade_signals": signals,
            "securities_accounts": accounts,
        },
    )
    monkeypatch.setattr(
        trading_manual,
        "resolve_market_reference_price",
        lambda symbol: (12.34, "realtime"),
    )

    response = trading_manual.manual_create_signal(
        {
            "symbol": "000001.SZ",
            "action": "buy",
            "size": 100,
            "securities_account_id": str(account_b),
        },
        current_user={"id": "user-1"},
    )

    signal = signals.docs[0]
    assert response["success"] is True
    assert signal["securities_account_id"] == str(account_b)
    assert signal["broker"] == "BrokerB"
    assert signal["account_id"] == "B456"
    assert signal["price"] is None
    assert signal["reference_price"] == 12.34
    assert signal["reference_price_source"] == "realtime"


def _manual_create_collections():
    account = {
        "_id": ObjectId(),
        "user_id": "user-1",
        "broker": "BrokerA",
        "account_id": "A123",
    }
    signals = _Collection()
    return signals, {
        "trade_signals": signals,
        "securities_accounts": _Collection([account]),
    }, account


def test_manual_create_limit_order_skips_reference_price(monkeypatch):
    signals, collections, account = _manual_create_collections()
    monkeypatch.setattr(trading_manual, "get_db_collections", lambda: collections)

    def _unexpected(symbol):
        raise AssertionError("limit orders must not resolve a market reference price")

    monkeypatch.setattr(trading_manual, "resolve_market_reference_price", _unexpected)

    trading_manual.manual_create_signal(
        {
            "symbol": "000001.SZ",
            "action": "buy",
            "size": 100,
            "price": 12.5,
            "securities_account_id": str(account["_id"]),
        },
        current_user={"id": "user-1"},
    )

    signal = signals.docs[0]
    assert signal["price"] == 12.5
    assert signal["reference_price"] is None
    assert signal["reference_price_source"] is None


def test_manual_create_market_order_rejects_when_reference_price_missing(monkeypatch):
    signals, collections, account = _manual_create_collections()
    monkeypatch.setattr(trading_manual, "get_db_collections", lambda: collections)
    monkeypatch.setattr(
        trading_manual,
        "resolve_market_reference_price",
        lambda symbol: (None, "unavailable"),
    )

    try:
        trading_manual.manual_create_signal(
            {
                "symbol": "000001.SZ",
                "action": "buy",
                "size": 100,
                "securities_account_id": str(account["_id"]),
            },
            current_user={"id": "user-1"},
        )
    except trading_manual.HTTPException as exc:
        assert exc.status_code == 400
        assert "参考行情价" in exc.detail
    else:
        raise AssertionError("expected market order without a quote to be rejected")

    assert signals.docs == []



def test_manual_create_rejects_unready_account(monkeypatch):
    account = {
        "_id": ObjectId(),
        "user_id": "user-1",
        "broker": "BrokerA",
        "account_id": "A123",
        "live_trading_enabled": True,
    }
    signals = _Collection()
    collections = {
        "trade_signals": signals,
        "securities_accounts": _Collection([account]),
        "worker_status": _Collection([]),
        "trader_accounts": _Collection([]),
        "qmt_clients": _Collection([]),
    }
    monkeypatch.setattr(trading_manual, "get_db_collections", lambda: collections)

    try:
        trading_manual.manual_create_signal(
            {
                "symbol": "000001.SZ",
                "action": "buy",
                "size": 100,
                "securities_account_id": str(account["_id"]),
            },
            current_user={"id": "user-1"},
        )
    except trading_manual.HTTPException as exc:
        assert exc.status_code == 400
        assert "未就绪" in exc.detail
    else:
        raise AssertionError("expected unready account to reject manual order")

    assert signals.docs == []


class _LedgerColl:
    """Small in-memory collection good enough for the manual-entry endpoint."""

    def __init__(self, docs=None):
        self.docs = list(docs or [])

    def find_one(self, query=None, sort=None):
        for doc in self.docs:
            if self._matches(doc, query or {}):
                return doc
        return None

    def find(self, query=None):
        return [doc for doc in self.docs if self._matches(doc, query or {})]

    def insert_one(self, doc):
        doc = dict(doc)
        doc.setdefault("_id", ObjectId())
        self.docs.append(doc)
        return _InsertResult(doc["_id"])

    def update_one(self, query, update):
        for doc in self.docs:
            if self._matches(doc, query):
                doc.update((update or {}).get("$set") or {})
                result = _InsertResult(doc["_id"])
                result.modified_count = 1
                result.matched_count = 1
                return result
        result = _InsertResult(None)
        result.modified_count = 0
        result.matched_count = 0
        return result

    def delete_one(self, query):
        for index, doc in enumerate(self.docs):
            if self._matches(doc, query):
                del self.docs[index]
                return _InsertResult(doc["_id"])
        return _InsertResult(None)

    def _matches(self, doc, query):
        for key, expected in query.items():
            if isinstance(expected, dict) and "$in" in expected:
                if doc.get(key) not in expected["$in"]:
                    return False
                continue
            if doc.get(key) != expected:
                return False
        return True


def _manual_entry_collections(cash=100000.0, positions=None, account_id=None):
    account_id = account_id or ObjectId()
    account = {
        "_id": account_id,
        "user_id": "user-1",
        "securities_account_id": str(account_id),
        "broker": "BrokerA",
        "account_id": "A123",
        "source": "manual",
        "cash": cash,
        "available_cash": cash,
        "buying_power": cash,
        "market_value": 0.0,
        "total_asset": cash,
        "synced_at": 1794415067.0,
    }
    return {
        "securities_accounts": _LedgerColl([account]),
        "trader_accounts": _LedgerColl([dict(account)]),
        "trader_positions": _LedgerColl(positions or []),
        "trade_executions": _LedgerColl(),
    }, account_id


def test_manual_entry_buy_updates_execution_position_and_cash(monkeypatch):
    collections, account_id = _manual_entry_collections()
    monkeypatch.setattr(trading_manual, "get_db_collections", lambda: collections)
    monkeypatch.setattr(trading_manual, "get_data_db", lambda: {})

    response = trading_manual.create_manual_execution(
        trading_manual.ManualExecutionRequest(
            securities_account_id=str(account_id),
            symbol="000951",
            action="buy",
            filled_size=100,
            filled_price=10.0,
            fee=5.0,
            traded_at="2026-12-11T10:30:00",
            note="broker app fill",
        ),
        current_user={"id": "user-1"},
    )

    execution = collections["trade_executions"].docs[0]
    assert execution["source"] == "manual_entry"
    assert execution["filled_size"] == 100
    assert execution["amount"] == 1000.0
    assert execution["position_applied"] is True

    position = collections["trader_positions"].docs[0]
    assert position["symbol"] == "000951.SZ"
    assert position["qty"] == 100
    assert position["avg_price"] == 10.0

    account = collections["trader_accounts"].docs[0]
    assert account["cash"] == 98995.0
    assert account["market_value"] == 1000.0
    assert account["total_asset"] == 99995.0
    assert response["account"]["total_asset"] == 99995.0


def test_manual_entry_sell_reduces_position(monkeypatch):
    account_id = ObjectId()
    position = {
        "_id": ObjectId(),
        "user_id": "user-1",
        "securities_account_id": str(account_id),
        "symbol": "000951.SZ",
        "qty": 100,
        "avg_price": 10.0,
        "last_price": 12.0,
        "market_value": 1200.0,
        "can_use_volume": 100,
        "source": "manual",
        "synced_at": 1794415067.0,
    }
    collections, account_id = _manual_entry_collections(
        cash=100000.0, positions=[position], account_id=account_id
    )
    monkeypatch.setattr(trading_manual, "get_db_collections", lambda: collections)
    monkeypatch.setattr(trading_manual, "get_data_db", lambda: {})

    trading_manual.create_manual_execution(
        trading_manual.ManualExecutionRequest(
            securities_account_id=str(account_id),
            symbol="000951.SZ",
            action="sell",
            filled_size=40,
            filled_price=12.0,
            fee=2.0,
        ),
        current_user={"id": "user-1"},
    )

    assert collections["trade_executions"].docs[0]["action"] == "sell"
    assert collections["trader_positions"].docs[0]["qty"] == 60
    assert collections["trader_positions"].docs[0]["avg_price"] == 10.0
    assert collections["trader_accounts"].docs[0]["cash"] == 100478.0


def test_manual_entry_rejects_oversell(monkeypatch):
    account_id = ObjectId()
    position = {
        "_id": ObjectId(),
        "user_id": "user-1",
        "securities_account_id": str(account_id),
        "symbol": "000951.SZ",
        "qty": 100,
        "avg_price": 10.0,
        "source": "manual",
    }
    collections, account_id = _manual_entry_collections(
        positions=[position], account_id=account_id
    )
    monkeypatch.setattr(trading_manual, "get_db_collections", lambda: collections)
    monkeypatch.setattr(trading_manual, "get_data_db", lambda: {})

    try:
        trading_manual.create_manual_execution(
            trading_manual.ManualExecutionRequest(
                securities_account_id=str(account_id),
                symbol="000951.SZ",
                action="sell",
                filled_size=200,
                filled_price=12.0,
            ),
            current_user={"id": "user-1"},
        )
    except trading_manual.HTTPException as exc:
        assert exc.status_code == 400
        assert "超过持仓" in exc.detail
    else:
        raise AssertionError("expected oversell to be rejected")

    assert collections["trade_executions"].docs == []


def test_manual_entry_rejects_insufficient_cash(monkeypatch):
    collections, account_id = _manual_entry_collections(cash=1000.0)
    monkeypatch.setattr(trading_manual, "get_db_collections", lambda: collections)
    monkeypatch.setattr(trading_manual, "get_data_db", lambda: {})

    try:
        trading_manual.create_manual_execution(
            trading_manual.ManualExecutionRequest(
                securities_account_id=str(account_id),
                symbol="000951.SZ",
                action="buy",
                filled_size=100,
                filled_price=11.0,
                fee=5.0,
            ),
            current_user={"id": "user-1"},
        )
    except trading_manual.HTTPException as exc:
        assert exc.status_code == 400
        assert "不足以支付" in exc.detail
    else:
        raise AssertionError("expected insufficient cash to be rejected")

    assert collections["trade_executions"].docs == []


def test_manual_entry_client_order_id_is_idempotent(monkeypatch):
    collections, account_id = _manual_entry_collections()
    monkeypatch.setattr(trading_manual, "get_db_collections", lambda: collections)
    monkeypatch.setattr(trading_manual, "get_data_db", lambda: {})

    payload = trading_manual.ManualExecutionRequest(
        securities_account_id=str(account_id),
        symbol="000951.SZ",
        action="buy",
        filled_size=100,
        filled_price=10.0,
        client_order_id="manual-client-1",
    )
    trading_manual.create_manual_execution(payload, current_user={"id": "user-1"})
    response = trading_manual.create_manual_execution(payload, current_user={"id": "user-1"})

    assert response["already_recorded"] is True
    assert len(collections["trade_executions"].docs) == 1
    assert len(collections["trader_positions"].docs) == 1


def test_manual_entry_records_optional_subaccount_id(monkeypatch):
    """Subaccount is optional: set it and the execution carries it; omit and it is unowned."""
    collections, account_id = _manual_entry_collections()
    monkeypatch.setattr(trading_manual, "get_db_collections", lambda: collections)
    monkeypatch.setattr(trading_manual, "get_data_db", lambda: {})

    trading_manual.create_manual_execution(
        trading_manual.ManualExecutionRequest(
            securities_account_id=str(account_id),
            symbol="000951",
            action="buy",
            filled_size=100,
            filled_price=10.0,
            subaccount_id="sa_967400d3",
        ),
        current_user={"id": "user-1"},
    )
    trading_manual.create_manual_execution(
        trading_manual.ManualExecutionRequest(
            securities_account_id=str(account_id),
            symbol="000951",
            action="buy",
            filled_size=100,
            filled_price=10.0,
        ),
        current_user={"id": "user-1"},
    )

    execs = collections["trade_executions"].docs
    assert execs[0]["subaccount_id"] == "sa_967400d3"
    assert "subaccount_id" not in execs[1]
