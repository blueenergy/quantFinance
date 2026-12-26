import re
import time
import pytest
from fastapi.testclient import TestClient
from routers import admin
from main import app


class FakeCollection:
    def __init__(self, docs=None):
        self.docs = docs or []

    def count_documents(self, query=None):
        if query is None or query == {}:
            return len(self.docs)
        # naive simple query handling
        if isinstance(query, dict) and '$gte' in str(query):
            return 0
        return len([d for d in self.docs if all(item in d.items() for item in query.items())])

    def find(self, query=None, sort=None):
        class Cursor(list):
            def sort(self, *args, **kwargs):
                return self

            def skip(self, n):
                return Cursor(list(self)[n:])

            def limit(self, n):
                return Cursor(list(self)[:n])

        return Cursor(self.docs)

    def find_one(self, query, sort=None):
        # return first doc matching symbol or id-like query
        for d in self.docs:
            match = True
            for k, v in query.items():
                if k == '_id':
                    # Accept direct string equality, or extract 24-hex substring from either side
                    ds = str(d.get('_id'))
                    vs = str(v)
                    m1 = re.search(r'([0-9a-fA-F]{24})', ds)
                    m2 = re.search(r'([0-9a-fA-F]{24})', vs)
                    if m1 and m2:
                        if m1.group(1) != m2.group(1):
                            match = False
                    else:
                        if ds != vs:
                            match = False
                elif d.get(k) != v:
                    match = False
            if match:
                return d
        return None


@pytest.mark.unit
def test_get_all_users_and_pagination(monkeypatch):
    # prepare fake users using ObjectId-like 24-char ids
    users = [{'_id': f"00000000000000000000000{i}", 'username': f'u{i}', 'created_at': i} for i in range(1, 6)]
    fake_collections = {
        'users': FakeCollection(users),
        'user_watchlists': FakeCollection([]),
        'login_logs': FakeCollection([]),
        'admin_logs': FakeCollection([]),
        'analysis_history': FakeCollection([])
    }

    # ensure admin functions that call get_db_collections() use our fakes
    monkeypatch.setattr(admin, 'get_db_collections', lambda: fake_collections)
    # also set module-level collections (some functions may use them)
    monkeypatch.setattr(admin, 'users_collection', fake_collections['users'])
    monkeypatch.setattr(admin, 'user_watchlists_collection', fake_collections['user_watchlists'])
    monkeypatch.setattr(admin, 'login_logs_collection', fake_collections['login_logs'])
    monkeypatch.setattr(admin, 'admin_logs_collection', fake_collections['admin_logs'])
    monkeypatch.setattr(admin, 'analysis_history_collection', fake_collections['analysis_history'])

    client = TestClient(app)
    # override admin auth dependency and noop the log_admin_action to avoid DB writes
    client.app.dependency_overrides[admin.get_current_admin_user] = lambda: {'id': 'admin1', 'username': 'admin'}
    monkeypatch.setattr(admin, 'log_admin_action', lambda *args, **kwargs: None)

    resp = client.get('/api/admin/users?page=1&page_size=2')
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}. Response: {resp.text}"
    j = resp.json()
    assert j['success'] is True
    assert 'users' in j['data']
    assert j['data']['pagination']['page_size'] == 2

    client.app.dependency_overrides.pop(admin.get_current_admin_user, None)
    monkeypatch.setattr(admin, 'log_admin_action', lambda *args, **kwargs: None)


@pytest.mark.unit
def test_get_user_detail(monkeypatch):
    user = {'_id': '000000000000000000000012', 'username': 'bob', 'email': 'b@x.com'}
    watchlist = {'user_id': '000000000000000000000012', 'symbols': ['000001', '000002']}
    login_logs = [{'_id': 'l1', 'user_id': '000000000000000000000012', 'login_time': 1}, {'_id': 'l2', 'user_id': '000000000000000000000012', 'login_time': 2}]

    fake_collections = {
        'users': FakeCollection([user]),
        'user_watchlists': FakeCollection([watchlist]),
        'login_logs': FakeCollection(login_logs),
        'admin_logs': FakeCollection([]),
        'analysis_history': FakeCollection([])
    }

    # ensure admin functions use fakes via get_db_collections and module-level vars
    monkeypatch.setattr(admin, 'get_db_collections', lambda: fake_collections)
    monkeypatch.setattr(admin, 'users_collection', fake_collections['users'])
    monkeypatch.setattr(admin, 'user_watchlists_collection', fake_collections['user_watchlists'])
    monkeypatch.setattr(admin, 'login_logs_collection', fake_collections['login_logs'])
    monkeypatch.setattr(admin, 'admin_logs_collection', fake_collections['admin_logs'])
    monkeypatch.setattr(admin, 'analysis_history_collection', fake_collections['analysis_history'])

    client = TestClient(app)
    client.app.dependency_overrides[admin.get_current_admin_user] = lambda: {'id': 'admin1', 'username': 'admin'}
    monkeypatch.setattr(admin, 'log_admin_action', lambda *args, **kwargs: None)

    # request the exact ObjectId-like id we put in the fake user
    resp = client.get('/api/admin/users/000000000000000000000012')
    assert resp.status_code == 200
    j = resp.json()
    assert j['data']['user']['username'] == 'bob'
    assert j['data']['statistics']['watchlist_count'] == 2

    client.app.dependency_overrides.pop(admin.get_current_admin_user, None)


@pytest.mark.unit
def test_list_qmt_clients_exposes_shm_endpoint_and_joined_status(monkeypatch):
    clients = [
        {
            "_id": "000000000000000000000001",
            "name": "国金证券-行情网关",
            "broker": "国金证券",
            "transport": "shm",
            "endpoint_kind": "quote_gateway",
            "node_id": "quantworks",
            "tag_prefix": "QMTQ_GJ_",
            "qmt_account_id": "8885156549",
            "config_path": "D:\\trading\\quantTrader\\config.qmt_shm.json",
            "model_name": "QMT_QUOTE_SHM_GATEWAY_GJ.py",
            "enabled": True,
            "sort_order": 26,
        },
        {
            "_id": "000000000000000000000002",
            "name": "旧 Mailbox",
            "broker": "国金证券",
            "mailbox_root": "/mnt/d/bqbox",
            "enabled": True,
            "sort_order": 1,
        },
    ]
    status = [
        {
            "node_id": "quantworks",
            "tag_prefix": "QMTQ_GJ_",
            "gateway_ok": True,
            "model_ok": True,
            "map_ok": True,
            "orders_enabled": None,
            "last_hb_at": 123.0,
            "hb_age_seconds": 5.0,
            "updated_at": "2026-12-26T00:00:00",
            "detail": "hb 5s ago",
        }
    ]
    fake_collections = {
        "qmt_clients": FakeCollection(clients),
        "qmt_endpoint_status": FakeCollection(status),
    }
    monkeypatch.setattr(admin, "get_db_collections", lambda: fake_collections)
    client = TestClient(app)
    client.app.dependency_overrides[admin.get_current_admin_user] = lambda: {"id": "a", "username": "admin"}
    resp = client.get("/api/admin/qmt-clients")
    client.app.dependency_overrides.pop(admin.get_current_admin_user, None)
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    by_name = {row["name"]: row for row in data}
    shm = by_name["国金证券-行情网关"]
    assert shm["transport"] == "shm"
    assert shm["endpoint_kind"] == "quote_gateway"
    assert shm["tag_prefix"] == "QMTQ_GJ_"
    assert shm["node_id"] == "quantworks"
    assert shm["status"]["gateway_ok"] is True
    assert shm["status"]["hb_age_seconds"] == 5.0
    legacy = by_name["旧 Mailbox"]
    assert legacy["transport"] == "file"
    assert legacy["endpoint_kind"] == "mailbox"
    assert "status" not in legacy


@pytest.mark.unit
def test_validate_qmt_endpoint_requires_tag_for_shm():
    with pytest.raises(Exception) as exc:
        admin._validate_qmt_endpoint({"transport": "shm", "endpoint_kind": "trade_gateway"})
    assert "tag_prefix" in str(exc.value)


@pytest.mark.unit
def test_qmt_clients_status_join_uses_node_and_tag(monkeypatch):
    clients = [
        {
            "_id": "000000000000000000000001",
            "name": "节点A",
            "broker": "国信证券",
            "transport": "shm",
            "endpoint_kind": "trade_gateway",
            "node_id": "node-a",
            "tag_prefix": "QMTEV_GS_",
            "enabled": True,
        },
        {
            "_id": "000000000000000000000002",
            "name": "节点B",
            "broker": "国信证券",
            "transport": "shm",
            "endpoint_kind": "trade_gateway",
            "node_id": "node-b",
            "tag_prefix": "QMTEV_GS_",
            "enabled": True,
        },
    ]
    status = [
        {"node_id": "node-a", "tag_prefix": "QMTEV_GS_", "gateway_ok": True, "hb_age_seconds": 5.0},
        {"node_id": "node-b", "tag_prefix": "QMTEV_GS_", "gateway_ok": False, "hb_age_seconds": 300.0},
    ]
    fake_collections = {
        "qmt_clients": FakeCollection(clients),
        "qmt_endpoint_status": FakeCollection(status),
    }
    monkeypatch.setattr(admin, "get_db_collections", lambda: fake_collections)
    client = TestClient(app)
    client.app.dependency_overrides[admin.get_current_admin_user] = lambda: {"id": "a", "username": "admin"}
    resp = client.get("/api/admin/qmt-clients")
    client.app.dependency_overrides.pop(admin.get_current_admin_user, None)
    assert resp.status_code == 200, resp.text
    by_name = {row["name"]: row for row in resp.json()["data"]}
    assert by_name["节点A"]["status"]["gateway_ok"] is True
    assert by_name["节点B"]["status"]["gateway_ok"] is False


@pytest.mark.unit
def test_list_qmt_nodes_reports_online_and_stale(monkeypatch):
    now = time.time()
    nodes = [
        {"_id": "n1", "node_id": "quantworks", "hostname": "QUANTWORKS", "last_seen_at": now - 10},
        {"_id": "n2", "node_id": "lan-2", "hostname": "LAN2", "last_seen_at": now - 600},
        {"_id": "n3", "node_id": "lan-3", "hostname": "LAN3"},
    ]
    fake_collections = {"qmt_nodes": FakeCollection(nodes)}
    monkeypatch.setattr(admin, "get_db_collections", lambda: fake_collections)
    client = TestClient(app)
    client.app.dependency_overrides[admin.get_current_admin_user] = lambda: {"id": "a", "username": "admin"}
    resp = client.get("/api/admin/qmt-nodes")
    client.app.dependency_overrides.pop(admin.get_current_admin_user, None)
    assert resp.status_code == 200, resp.text
    by_id = {row["node_id"]: row for row in resp.json()["data"]}
    assert by_id["quantworks"]["online"] is True
    assert by_id["lan-2"]["online"] is False
    assert by_id["lan-3"]["online"] is None


@pytest.mark.unit
def test_validate_qmt_endpoint_requires_node_for_shm():
    with pytest.raises(Exception) as exc:
        admin._validate_qmt_endpoint(
            {"transport": "shm", "endpoint_kind": "trade_gateway", "tag_prefix": "QMTEV_X_"}
        )
    assert "node_id" in str(exc.value)


@pytest.mark.unit
def test_validate_executor_mapping_requires_node_for_shm():
    with pytest.raises(Exception) as exc:
        admin._validate_executor_mapping(
            {
                "executor_transport": "qmt_shm",
                "qmt_account_id": "330030210437",
                "qmt_shm_tag": "QMTEV_GS_",
            }
        )
    assert "executor_node_id" in str(exc.value)
    admin._validate_executor_mapping(
        {
            "executor_transport": "qmt_shm",
            "qmt_account_id": "330030210437",
            "qmt_shm_tag": "QMTEV_GS_",
            "executor_node_id": "quantworks",
        }
    )


@pytest.mark.unit
def test_qmt_shm_tag_is_unique_per_node():
    existing = {
        "_id": "000000000000000000000001",
        "transport": "shm",
        "node_id": "node-a",
        "tag_prefix": "QMTEV_GS_",
    }
    col = FakeCollection([existing])
    # same tag on another node is fine
    admin._check_qmt_shm_tag_unique(
        col,
        {"transport": "shm", "node_id": "node-b", "tag_prefix": "QMTEV_GS_"},
    )
    with pytest.raises(Exception) as exc:
        admin._check_qmt_shm_tag_unique(
            col,
            {"transport": "shm", "node_id": "node-a", "tag_prefix": "QMTEV_GS_"},
        )
    assert "已存在" in str(exc.value)
