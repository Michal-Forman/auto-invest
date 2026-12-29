# Standard library
from dataclasses import replace
from typing import Any, Dict
from unittest.mock import MagicMock

# Third-party
from fastapi.testclient import TestClient
import pytest
from pytest_mock import MockerFixture

# Local
from api.main import app
from tests.conftest import _TEST_USER_RECORD

client = TestClient(app)


@pytest.fixture
def mock_supabase(mocker: MockerFixture) -> MagicMock:
    mocker.patch(
        "api.routers.profile.UserRecord.from_db", return_value=_TEST_USER_RECORD
    )
    return mocker.patch("api.routers.profile.supabase")


def _written(mock_supabase: MagicMock) -> Dict[str, Any]:
    """The column values the PATCH sent to the users table."""
    return mock_supabase.table.return_value.update.call_args.args[0]


def test_explicit_null_clears_the_non_czk_cash_override(
    mock_supabase: MagicMock,
) -> None:
    """An emptied field must store NULL ("track automatically"), not be dropped and
    not become 0, which would declare that no foreign cash is held."""
    resp = client.patch("/profile", json={"pie_id": 7, "t212_non_czk_cash": None})

    assert resp.status_code == 200
    assert _written(mock_supabase) == {"pie_id": 7, "t212_non_czk_cash": None}


def test_omitted_override_is_left_alone(mock_supabase: MagicMock) -> None:
    client.patch("/profile", json={"pie_id": 7})

    assert _written(mock_supabase) == {"pie_id": 7}


def test_override_amount_is_stored(mock_supabase: MagicMock) -> None:
    client.patch("/profile", json={"t212_non_czk_cash": 2300})

    assert _written(mock_supabase) == {"t212_non_czk_cash": 2300.0}


def test_nulls_in_other_fields_are_still_ignored(mock_supabase: MagicMock) -> None:
    client.patch("/profile", json={"pie_id": None, "t212_deposit_vs": None})

    mock_supabase.table.return_value.update.assert_not_called()


def test_profile_exposes_the_tracked_foreign_cash(mocker: MockerFixture) -> None:
    record = replace(
        _TEST_USER_RECORD,
        t212_foreign_cash={"HUF": "17148.91", "USD": "49.26"},
        t212_foreign_cash_cursor="newest",
    )
    mocker.patch("api.routers.profile.get_user_record", return_value=record)

    data = client.get("/profile").json()

    assert data["t212_foreign_cash"] == {"HUF": "17148.91", "USD": "49.26"}
    assert data["t212_non_czk_cash"] is None
    # the cursor is internal bookkeeping
    assert "t212_foreign_cash_cursor" not in data
