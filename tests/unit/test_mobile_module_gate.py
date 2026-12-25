"""Server-side module gates for the mobile-facing read endpoints."""

import pytest
from fastapi import HTTPException

from routers import etf_national_team, securities_account, trader


def _assert_403(call):
    with pytest.raises(HTTPException) as exc:
        call()
    assert exc.value.status_code == 403
    assert "未开通" in str(exc.value.detail)


@pytest.mark.parametrize(
    "endpoint, kwargs",
    [
        (etf_national_team.get_national_team_dates, {"limit": 5}),
        (etf_national_team.get_national_team_history, {"as_of": None, "limit": 5}),
        (etf_national_team.get_national_team_snapshot, {"trade_date": None, "as_of": None}),
        (etf_national_team.get_national_team_entry_ladder, {"trade_date": None, "index": None}),
        (etf_national_team.get_national_team_curve, {"code": "510300.SH", "trade_date": None, "as_of": None}),
    ],
)
def test_national_team_endpoints_require_module(endpoint, kwargs):
    _assert_403(lambda: endpoint(current_user={"id": "user-1"}, **kwargs))


@pytest.mark.parametrize("entitlements", [None, [], ["watchlist"]])
def test_national_team_rejects_unrelated_entitlements(entitlements):
    user = {"id": "user-1"}
    if entitlements is not None:
        user["entitlements"] = entitlements
    _assert_403(
        lambda: etf_national_team.get_national_team_snapshot(
            trade_date=None, as_of=None, current_user=user
        )
    )


def test_securities_accounts_requires_module():
    _assert_403(
        lambda: securities_account.list_accounts(current_user={"id": "user-1"})
    )


def test_trader_read_endpoints_require_securities_module():
    user = {"id": "user-1"}
    _assert_403(
        lambda: trader.get_positions(
            securities_account_id=None, all_accounts=False, current_user=user
        )
    )
    _assert_403(
        lambda: trader.get_account(securities_account_id=None, current_user=user)
    )
    _assert_403(
        lambda: trader.get_account_equity(
            securities_account_id=None,
            start_date=None,
            end_date=None,
            include_live=True,
            current_user=user,
        )
    )
