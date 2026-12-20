# Standard library
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Dict, List
from unittest.mock import MagicMock, patch
from uuid import UUID

# Third-party
from freezegun import freeze_time
import pytest
from pytest_mock import MockerFixture

# Local
from core.db.btc_withdrawals import BtcWithdrawal
from core.db.mails import Mail
from core.db.orders import Order
from core.db.runs import Run
from core.funding import ExchangeFunding
from core.mailer import (
    _FEE_RATIO_THRESHOLD,
    _FX_DRIFT_THRESHOLD,
    _SLIPPAGE_THRESHOLD,
    Mailer,
)
from core.settings import PortfolioSettings, UserSettings

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NOW = datetime(2026, 3, 3, 9, 0, 0, tzinfo=timezone.utc)
_RUN_ID = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")


def _make_run(**overrides: Any) -> Run:
    defaults: Dict[str, Any] = {
        "id": _RUN_ID,
        "started_at": _NOW,
        "finished_at": _NOW,
        "status": "FINISHED",
        "invest_amount": 5000.0,
        "invest_interval": "0 9 * * *",
        "t212_default_weight": 95.0,
        "btc_default_weight": 0.05,
        "test": False,
    }
    defaults.update(overrides)
    return Run(**defaults)


def _make_order(**overrides: Any) -> Order:
    defaults: Dict[str, Any] = {
        "run_id": _RUN_ID,
        "exchange": "T212",
        "instrument_type": "ETF",
        "t212_ticker": "VWCEd_EQ",
        "yahoo_symbol": "VWCE.DE",
        "name": "Vanguard FTSE All-World",
        "currency": "EUR",
        "side": "BUY",
        "order_type": "MARKET",
        "fx_rate": 25.0,
        "price": 100.0,
        "quantity": 2.5,
        "total": 250.0,
        "total_czk": 6250.0,
        "extended_hours": False,
        "multiplier": 1.0,
        "submitted_at": _NOW,
        "status": "FILLED",
    }
    defaults.update(overrides)
    return Order(**defaults)


_TEST_PORTFOLIO = PortfolioSettings(
    pie_id=1,
    t212_weight=95,
    btc_weight=0.05,
    invest_amount=5000.0,
    invest_interval="0 9 * * *",
    balance_buffer=1.5,
    balance_alert_days=7,
    btc_withdrawal_treshold=500000,
)


def _make_user_settings(**overrides: Any) -> UserSettings:
    defaults: Dict[str, Any] = {
        "user_id": "test-user-id",
        "t212_id_key": "test-t212-key",
        "t212_private_key": "test-t212-priv",
        "coinmate_client_id": 1,
        "coinmate_public_key": "test-pub",
        "coinmate_private_key": "test-priv",
        "mail_recipient": "test@example.com",
        "t212_deposit_account": None,
        "t212_deposit_vs": None,
        "coinmate_deposit_account": None,
        "coinmate_deposit_vs": None,
        "btc_external_adress": "bc1qexampleaddressfortesting",
        "portfolio": _TEST_PORTFOLIO,
        "env": "dev",
    }
    defaults.update(overrides)
    return UserSettings(**defaults)


def _make_mailer(**overrides: Any) -> Mailer:
    return Mailer(_make_user_settings(**overrides))


def _patch_smtp_and_logo(mocker: MockerFixture) -> MagicMock:
    """Patch smtplib.SMTP_SSL and logo file open so no real network/disk is needed."""
    mock_server = MagicMock()
    mock_smtp_cls = mocker.patch("core.mailer.smtplib.SMTP_SSL")
    mock_smtp_cls.return_value.__enter__.return_value = mock_server
    # Patch open only for the logo so templates still load from disk
    import builtins

    real_open = builtins.open

    def _selective_open(path: str, *args: Any, **kwargs: Any) -> Any:
        if "logo_white.png" in str(path):
            m = MagicMock()
            m.__enter__ = MagicMock(
                return_value=MagicMock(read=MagicMock(return_value=b"PNG"))
            )
            m.__exit__ = MagicMock(return_value=False)
            return m
        return real_open(path, *args, **kwargs)

    mocker.patch("builtins.open", side_effect=_selective_open)
    return mock_server


# ---------------------------------------------------------------------------
# Tests: _load_template
# ---------------------------------------------------------------------------


class TestLoadTemplate:
    def test_returns_template_object_for_investment_confirmation(self) -> None:
        tmpl = Mailer._load_template("investment_confirmation.html")
        # Template should contain the placeholder used in send_investment_confirmation
        assert "run_id_short" in tmpl.template

    def test_returns_template_object_for_error_alert(self) -> None:
        tmpl = Mailer._load_template("error_alert.html")
        assert "banner_message" in tmpl.template

    def test_returns_template_object_for_monthly_summary(self) -> None:
        tmpl = Mailer._load_template("monthly_summary.html")
        assert "month_label" in tmpl.template

    def test_returns_template_object_for_balance_alert(self) -> None:
        tmpl = Mailer._load_template("balance_alert.html")
        assert "date_label" in tmpl.template

    def test_raises_for_nonexistent_template(self) -> None:
        with pytest.raises(FileNotFoundError):
            Mailer._load_template("nonexistent.html")


# ---------------------------------------------------------------------------
# Tests: _send
# ---------------------------------------------------------------------------


class TestSend:
    def test_send_calls_smtp_login_and_send_message(
        self, mocker: MockerFixture
    ) -> None:
        mock_server = _patch_smtp_and_logo(mocker)
        mocker.patch("core.mailer.Mail.post_to_db")

        mailer = _make_mailer()
        mailer._send("Subject", "plain", "<html>body</html>", "error_alert")

        mock_server.login.assert_called_once_with(mailer.my_mail, mailer.mail_password)
        mock_server.send_message.assert_called_once()

    def test_send_persists_to_db_after_success(self, mocker: MockerFixture) -> None:
        _patch_smtp_and_logo(mocker)
        mock_post = mocker.patch("core.mailer.Mail.post_to_db")

        mailer = _make_mailer()
        mailer._send(
            "Subject", "plain", "<html/>", "investment_confirmation", period="2026-03"
        )

        mock_post.assert_called_once()

    def test_send_does_not_persist_to_db_on_smtp_failure(
        self, mocker: MockerFixture
    ) -> None:
        _patch_smtp_and_logo(mocker)
        mock_post = mocker.patch("core.mailer.Mail.post_to_db")
        # Make SMTP_SSL context manager raise on send_message
        mock_server = MagicMock()
        mock_server.send_message.side_effect = Exception("SMTP failure")
        mock_smtp_cls = mocker.patch("core.mailer.smtplib.SMTP_SSL")
        mock_smtp_cls.return_value.__enter__.return_value = mock_server

        mailer = _make_mailer()
        with pytest.raises(Exception, match="SMTP failure"):
            mailer._send("Subject", "plain", "<html/>", "error_alert")

        mock_post.assert_not_called()

    def test_send_raises_on_smtp_failure(self, mocker: MockerFixture) -> None:
        _patch_smtp_and_logo(mocker)
        mocker.patch("core.mailer.Mail.post_to_db")
        mock_server = MagicMock()
        mock_server.login.side_effect = OSError("Connection refused")
        mock_smtp_cls = mocker.patch("core.mailer.smtplib.SMTP_SSL")
        mock_smtp_cls.return_value.__enter__.return_value = mock_server

        mailer = _make_mailer()
        with pytest.raises(OSError):
            mailer._send("Subject", "plain", "<html/>", "error_alert")

    def test_send_sets_correct_email_headers(self, mocker: MockerFixture) -> None:
        mock_server = _patch_smtp_and_logo(mocker)
        mocker.patch("core.mailer.Mail.post_to_db")

        mailer = _make_mailer()
        mailer._send("My Subject", "plain", "<html/>", "error_alert")

        sent_msg = mock_server.send_message.call_args[0][0]
        assert sent_msg["Subject"] == "My Subject"
        assert sent_msg["From"] == mailer.my_mail
        assert sent_msg["To"] == mailer.mail_recipient

    def test_send_passes_period_to_mail(self, mocker: MockerFixture) -> None:
        _patch_smtp_and_logo(mocker)
        captured: list = []

        def _capture_post(self_mail: Any) -> None:  # type: ignore[misc]
            captured.append(self_mail)

        mocker.patch("core.mailer.Mail.post_to_db", _capture_post)

        mailer = _make_mailer()
        mailer._send("Subject", "plain", "<html/>", "monthly_summary", period="2026-02")

        # Mail.post_to_db is an instance method patched at class level; check via Mail constructor
        # Instead verify via mock call args on the Mail class
        # Re-patch properly:
        mocker.stopall()

        _patch_smtp_and_logo(mocker)
        mock_mail_cls = mocker.patch("core.mailer.Mail")
        mock_mail_instance = MagicMock()
        mock_mail_cls.return_value = mock_mail_instance

        mailer._send("Subject", "plain", "<html/>", "monthly_summary", period="2026-02")

        mock_mail_cls.assert_called_once_with(
            type="monthly_summary",
            subject="Subject",
            period="2026-02",
            user_id="test-user-id",
        )
        mock_mail_instance.post_to_db.assert_called_once()


# ---------------------------------------------------------------------------
# Tests: send_investment_confirmation
# ---------------------------------------------------------------------------


class TestSendInvestmentConfirmation:
    def test_calls_send_with_correct_subject(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        orders = [_make_order(t212_ticker="VWCEd_EQ", exchange="T212")]
        dist = {"VWCEd_EQ": Decimal("5000")}
        mults = {"VWCEd_EQ": Decimal("1")}

        _make_mailer().send_investment_confirmation(run, orders, dist, mults)

        mock_send.assert_called_once()
        subject = mock_send.call_args[0][0]
        assert "Investment complete" in subject

    def test_plain_text_contains_run_id(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        _make_mailer().send_investment_confirmation(
            run, [], {"VWCEd_EQ": Decimal("1000")}, {"VWCEd_EQ": Decimal("1.2")}
        )
        plain = mock_send.call_args[0][1]
        assert str(_RUN_ID) in plain

    def test_plain_text_contains_total_czk(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        dist = {"VWCE": Decimal("3000"), "BTC": Decimal("2000")}
        _make_mailer().send_investment_confirmation(run, [], dist, {})
        plain = mock_send.call_args[0][1]
        assert "5000" in plain

    def test_html_contains_ticker(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        dist = {"VWCEd_EQ": Decimal("4000"), "BTC": Decimal("1000")}
        _make_mailer().send_investment_confirmation(
            run, [], dist, {"VWCEd_EQ": Decimal("1.5")}
        )
        html = mock_send.call_args[0][2]
        assert "VWCEd_EQ" in html
        assert "BTC" in html

    def test_html_shows_boosted_multiplier_in_green(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        dist = {"VWCE": Decimal("5000")}
        mults = {"VWCE": Decimal("1.5")}
        _make_mailer().send_investment_confirmation(run, [], dist, mults)
        html = mock_send.call_args[0][2]
        assert "#16a34a" in html  # green color for mult > 1.0

    def test_html_shows_exchange_from_orders(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        order = _make_order(t212_ticker="VWCE", exchange="COINMATE")
        dist = {"VWCE": Decimal("5000")}
        _make_mailer().send_investment_confirmation(run, [order], dist, {})
        html = mock_send.call_args[0][2]
        assert "COINMATE" in html

    def test_mail_type_is_investment_confirmation(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        _make_mailer().send_investment_confirmation(
            run, [], {"VWCE": Decimal("1000")}, {}
        )
        assert mock_send.call_args.kwargs["mail_type"] == "investment_confirmation"

    def test_rows_sorted_by_czk_descending(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        dist = {"SMALL": Decimal("100"), "BIG": Decimal("4000"), "MID": Decimal("900")}
        _make_mailer().send_investment_confirmation(run, [], dist, {})
        html = mock_send.call_args[0][2]
        # BIG should appear before MID before SMALL in HTML
        assert html.index("BIG") < html.index("MID") < html.index("SMALL")


_T212_REJECTION = {
    "type": "/api-errors/insufficient-free-for-stocks-buy",
    "title": "Error while placing the order",
    "detail": "Insufficient funds",
    "status": 400,
}


def _rejected(ticker: str, total_czk: float) -> Order:
    """A T212 order rejected at placement for insufficient funds."""
    return _make_order(
        t212_ticker=ticker,
        total_czk=total_czk,
        status="FAILED",
        error="400 Client Error: Bad Request for url: https://live.trading212.com/api/v0/equity/orders/market",
        response=_T212_REJECTION,
    )


class TestInvestmentConfirmationWithRejectedOrders:
    """A rejected order must never go out under the green "complete" subject."""

    @staticmethod
    def _send(mocker: MockerFixture, orders: List[Order], **run: Any) -> Any:
        mock_send = mocker.patch.object(Mailer, "_send")
        dist = {o.t212_ticker: Decimal(str(o.total_czk)) for o in orders}
        _make_mailer().send_investment_confirmation(_make_run(**run), orders, dist, {})
        return mock_send.call_args

    def _partial(self, mocker: MockerFixture, **run: Any) -> Any:
        return self._send(
            mocker,
            [
                _make_order(t212_ticker="VWCEd_EQ", total_czk=700.0),
                _rejected("KKR_US_EQ", 200.0),
                _rejected("EMIMl_EQ", 100.0),
            ],
            **run,
        )

    def test_partial_failure_subject_counts_the_failed_orders(
        self, mocker: MockerFixture
    ) -> None:
        subject = self._partial(mocker)[0][0]
        assert subject.startswith("⚠️")
        assert "2 of 3 orders failed" in subject
        assert "Investment incomplete" in subject
        assert "✅" not in subject

    def test_partial_failure_uses_its_own_mail_type(
        self, mocker: MockerFixture
    ) -> None:
        assert self._partial(mocker).kwargs["mail_type"] == "investment_incomplete"

    def test_plain_text_names_each_failed_ticker_with_the_exchange_reason(
        self, mocker: MockerFixture
    ) -> None:
        plain = self._partial(mocker)[0][1]
        assert "Not bought:" in plain
        for ticker in ("KKR_US_EQ", "EMIMl_EQ"):
            line = next(l for l in plain.splitlines() if l.strip().startswith(ticker))
            assert "Insufficient funds" in line
        # The raw HTTP error says nothing useful and must not be what the user reads
        assert "400 Client Error" not in plain

    def test_total_counts_only_what_was_placed(self, mocker: MockerFixture) -> None:
        call = self._partial(mocker)
        assert "Placed CZK: 700 of 1000 planned" in call[0][1]
        html = call[0][2]
        assert "Total Invested" not in html
        assert "of 1\u00a0000 CZK planned" in html

    def test_html_banner_lists_failed_orders(self, mocker: MockerFixture) -> None:
        html = self._partial(mocker)[0][2]
        assert "2 of 3 orders were rejected and not bought." in html
        assert "Insufficient funds" in html
        # Status cells only: "Placed" is also the label of the total card
        assert html.count(">Failed</td>") == 2
        assert html.count(">Placed</td>") == 1

    def test_all_orders_rejected_is_reported_as_a_failure(
        self, mocker: MockerFixture
    ) -> None:
        call = self._send(
            mocker, [_rejected("KKR_US_EQ", 200.0), _rejected("EMIMl_EQ", 100.0)]
        )
        subject = call[0][0]
        assert subject.startswith("🔴")
        assert "all 2 orders rejected" in subject
        assert "Nothing was bought" in call[0][1]
        assert call.kwargs["mail_type"] == "investment_incomplete"

    def test_unknown_status_counts_as_failed(self, mocker: MockerFixture) -> None:
        """Same rule as Run.process_new_run_data, so email and run row agree."""
        call = self._send(
            mocker,
            [
                _make_order(t212_ticker="VWCEd_EQ", total_czk=700.0),
                _make_order(t212_ticker="KKR_US_EQ", total_czk=300.0, status="UNKNOWN"),
            ],
        )
        assert "1 of 2 orders failed" in call[0][0]

    def test_submitted_orders_are_not_failures(self, mocker: MockerFixture) -> None:
        """Orders queued for market open are the normal case, not a problem."""
        call = self._send(
            mocker,
            [
                _make_order(
                    t212_ticker="VWCEd_EQ", total_czk=700.0, status="SUBMITTED"
                ),
                _make_order(t212_ticker="BTC", total_czk=300.0, status="FILLED"),
            ],
        )
        assert call[0][0] == "✅ [auto-invest] Investment complete"
        assert call.kwargs["mail_type"] == "investment_confirmation"
        assert "Total Invested" in call[0][2]
        assert "rejected" not in call[0][2]

    def test_one_time_run_keeps_its_wording(self, mocker: MockerFixture) -> None:
        subject = self._partial(mocker, investment_type="one_time")[0][0]
        assert "One-time investment incomplete: 2 of 3 orders failed" in subject

    def test_exchange_reason_is_html_escaped(self, mocker: MockerFixture) -> None:
        order = _make_order(
            t212_ticker="KKR_US_EQ",
            total_czk=300.0,
            status="FAILED",
            response={"detail": "<b>bad</b> & worse"},
        )
        html = self._send(mocker, [order])[0][2]
        assert "<b>bad</b>" not in html
        assert "&lt;b&gt;bad&lt;/b&gt; &amp; worse" in html


# ---------------------------------------------------------------------------
# Tests: send_error_alert
# ---------------------------------------------------------------------------


class TestSendErrorAlert:
    def test_subject_contains_error_indicator(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        try:
            raise ValueError("something failed")
        except ValueError as e:
            _make_mailer().send_error_alert(e)
        subject = mock_send.call_args[0][0]
        assert "ERROR" in subject

    def test_plain_contains_error_repr(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        try:
            raise ValueError("boom")
        except ValueError as e:
            _make_mailer().send_error_alert(e)
        plain = mock_send.call_args[0][1]
        assert "ValueError" in plain
        assert "boom" in plain

    def test_plain_contains_run_info_when_run_provided(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        try:
            raise RuntimeError("db error")
        except RuntimeError as e:
            _make_mailer().send_error_alert(e, run=run)
        plain = mock_send.call_args[0][1]
        assert str(_RUN_ID) in plain

    def test_plain_contains_generic_message_without_run(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        try:
            raise RuntimeError("unexpected")
        except RuntimeError as e:
            _make_mailer().send_error_alert(e)
        plain = mock_send.call_args[0][1]
        assert "unexpected error" in plain.lower()

    def test_html_contains_run_id_block_when_run_provided(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        try:
            raise RuntimeError("oops")
        except RuntimeError as e:
            _make_mailer().send_error_alert(e, run=run)
        html = mock_send.call_args[0][2]
        assert "Run ID" in html
        assert str(_RUN_ID)[:8] in html

    def test_html_has_no_run_block_without_run(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        try:
            raise RuntimeError("oops")
        except RuntimeError as e:
            _make_mailer().send_error_alert(e)
        html = mock_send.call_args[0][2]
        assert "Run ID" not in html

    def test_mail_type_is_error_alert(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        try:
            raise ValueError("err")
        except ValueError as e:
            _make_mailer().send_error_alert(e)
        assert mock_send.call_args.kwargs["mail_type"] == "error_alert"

    def test_plain_contains_traceback(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        try:
            raise ValueError("traceback test")
        except ValueError as e:
            _make_mailer().send_error_alert(e)
        plain = mock_send.call_args[0][1]
        assert "Traceback" in plain


# ---------------------------------------------------------------------------
# Tests: _compute_warnings (pure static method)
# ---------------------------------------------------------------------------


class TestComputeWarnings:
    def test_no_warnings_for_normal_order(self) -> None:
        o = _make_order(
            status="FILLED",
            price=100.0,
            fill_price=100.5,  # 0.5% slippage — below 3% threshold
            fee_czk=5.0,
            filled_total_czk=5000.0,  # 0.1% fee — below 0.5%
            fill_fx_rate=25.0,
            fx_rate=25.0,
        )
        assert Mailer._compute_warnings([o]) == []

    def test_price_slippage_warning_above_threshold(self) -> None:
        o = _make_order(
            status="FILLED",
            price=100.0,
            fill_price=105.0,  # 5% slippage
        )
        warnings = Mailer._compute_warnings([o])
        assert len(warnings) == 1
        assert warnings[0]["type"] == "Price slippage"
        assert "above" in warnings[0]["detail"]

    def test_price_slippage_below_warn_when_fill_below_price(self) -> None:
        o = _make_order(
            status="FILLED",
            price=100.0,
            fill_price=90.0,  # 10% below
        )
        warnings = Mailer._compute_warnings([o])
        assert any(
            w["type"] == "Price slippage" and "below" in w["detail"] for w in warnings
        )

    def test_high_fee_warning(self) -> None:
        o = _make_order(
            status="FILLED",
            fee_czk=100.0,
            filled_total_czk=1000.0,  # 10% fee
        )
        warnings = Mailer._compute_warnings([o])
        assert any(w["type"] == "High fee" for w in warnings)

    def test_fx_shift_warning(self) -> None:
        o = _make_order(
            status="FILLED",
            currency="EUR",
            fx_rate=25.0,
            fill_fx_rate=20.0,  # large drift
        )
        warnings = Mailer._compute_warnings([o])
        assert any(w["type"] == "FX shift" for w in warnings)

    def test_no_fx_warning_for_czk_orders(self) -> None:
        o = _make_order(
            status="FILLED",
            currency="CZK",
            fx_rate=1.0,
            fill_fx_rate=0.8,  # would be large drift but CZK order
        )
        warnings = Mailer._compute_warnings([o])
        assert not any(w["type"] == "FX shift" for w in warnings)

    def test_skips_non_filled_orders(self) -> None:
        o = _make_order(
            status="SUBMITTED",
            price=100.0,
            fill_price=200.0,  # would trigger slippage if FILLED
        )
        assert Mailer._compute_warnings([o]) == []

    def test_groups_repeated_warnings_for_same_ticker(self) -> None:
        o1 = _make_order(
            status="FILLED", t212_ticker="VWCE", price=100.0, fill_price=110.0
        )
        o2 = _make_order(
            status="FILLED", t212_ticker="VWCE", price=100.0, fill_price=115.0
        )
        warnings = Mailer._compute_warnings([o1, o2])
        vwce_slip = [
            w
            for w in warnings
            if w["ticker"] == "VWCE" and w["type"] == "Price slippage"
        ]
        assert len(vwce_slip) == 1
        assert "2×" in vwce_slip[0]["detail"]

    def test_groups_averages_pct_correctly(self) -> None:
        o1 = _make_order(
            status="FILLED", t212_ticker="BTC", price=100.0, fill_price=110.0
        )
        o2 = _make_order(
            status="FILLED", t212_ticker="BTC", price=100.0, fill_price=120.0
        )
        warnings = Mailer._compute_warnings([o1, o2])
        btc = [w for w in warnings if w["ticker"] == "BTC"][0]
        # avg slippage = (10 + 20) / 2 = 15%
        assert "15.0" in btc["detail"]

    def test_multiple_warning_types_for_same_order(self) -> None:
        o = _make_order(
            status="FILLED",
            price=100.0,
            fill_price=110.0,  # slippage
            fee_czk=200.0,
            filled_total_czk=1000.0,  # high fee
            currency="EUR",
            fx_rate=25.0,
            fill_fx_rate=20.0,  # fx shift
        )
        warnings = Mailer._compute_warnings([o])
        types = {w["type"] for w in warnings}
        assert "Price slippage" in types
        assert "High fee" in types
        assert "FX shift" in types

    def test_empty_orders_list(self) -> None:
        assert Mailer._compute_warnings([]) == []

    def test_fx_better_direction(self) -> None:
        o = _make_order(
            status="FILLED",
            currency="USD",
            fx_rate=20.0,
            fill_fx_rate=25.0,  # better (more CZK per USD)
        )
        warnings = Mailer._compute_warnings([o])
        fx_w = [w for w in warnings if w["type"] == "FX shift"]
        assert fx_w and "better" in fx_w[0]["detail"]


# ---------------------------------------------------------------------------
# Tests: send_monthly_summary
# ---------------------------------------------------------------------------


class TestSendMonthlySummary:
    def test_returns_early_when_no_runs(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_monthly_summary([], [])
        mock_send.assert_not_called()

    def test_subject_contains_month_label(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        _make_mailer().send_monthly_summary([run], [])
        subject = mock_send.call_args[0][0]
        assert "March 2026" in subject

    def test_plain_contains_total_czk(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        orders = [
            _make_order(t212_ticker="VWCE", total_czk=3000.0, status="FILLED"),
            _make_order(t212_ticker="BTC", total_czk=2000.0, status="FILLED"),
        ]
        _make_mailer().send_monthly_summary([run], orders)
        plain = mock_send.call_args[0][1]
        assert "5000" in plain

    def test_plain_shows_no_issues_when_clean(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        _make_mailer().send_monthly_summary([run], [])
        plain = mock_send.call_args[0][1]
        assert "No issues" in plain

    def test_plain_shows_failed_run_info(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        failed = _make_run(
            status="FAILED",
            error="Timed out",
            id=UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"),
        )
        _make_mailer().send_monthly_summary([run], [], failed_runs=[failed])
        plain = mock_send.call_args[0][1]
        assert "FAILED" in plain
        assert "Timed out" in plain

    def test_plain_shows_failed_order_info(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        bad_order = _make_order(status="FAILED", error="Insufficient funds")  # type: ignore[arg-type]
        _make_mailer().send_monthly_summary([run], [bad_order])
        plain = mock_send.call_args[0][1]
        assert "Insufficient funds" in plain

    def test_html_contains_no_warnings_block_when_clean(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        _make_mailer().send_monthly_summary([run], [])
        html = mock_send.call_args[0][2]
        assert "No warnings" in html

    def test_html_contains_warnings_table_when_warnings_present(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        # Order with large slippage
        order = _make_order(status="FILLED", price=100.0, fill_price=120.0)
        _make_mailer().send_monthly_summary([run], [order])
        html = mock_send.call_args[0][2]
        assert "Price slippage" in html

    def test_html_contains_no_issues_block_when_clean(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        _make_mailer().send_monthly_summary([run], [])
        html = mock_send.call_args[0][2]
        assert "No issues found" in html

    def test_html_contains_issues_table_with_failed_run(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        failed = _make_run(status="FAILED", error="Order expired")
        _make_mailer().send_monthly_summary([run], [], failed_runs=[failed])
        html = mock_send.call_args[0][2]
        assert "FAILED RUN" in html
        assert "Order expired" in html

    def test_mail_type_is_monthly_summary(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        _make_mailer().send_monthly_summary([run], [])
        assert mock_send.call_args.kwargs["mail_type"] == "monthly_summary"

    def test_period_kwarg_matches_anchor_run_month(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run(started_at=datetime(2026, 2, 5, 9, 0, 0, tzinfo=timezone.utc))
        _make_mailer().send_monthly_summary([run], [])
        # period passed as keyword
        assert mock_send.call_args[1].get("period") == "2026-02"

    def test_excludes_failed_orders_from_ticker_totals(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run = _make_run()
        good = _make_order(t212_ticker="VWCE", total_czk=3000.0, status="FILLED")
        bad = _make_order(t212_ticker="VWCE", total_czk=9999.0, status="FAILED")  # type: ignore[arg-type]
        _make_mailer().send_monthly_summary([run], [good, bad])
        plain = mock_send.call_args[0][1]
        assert "3000" in plain
        assert "12999" not in plain  # bad order should not inflate total

    def test_anchor_run_uses_earliest_start_date(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        run1 = _make_run(started_at=datetime(2026, 3, 15, 9, 0, 0, tzinfo=timezone.utc))
        run2 = _make_run(started_at=datetime(2026, 3, 3, 9, 0, 0, tzinfo=timezone.utc))
        _make_mailer().send_monthly_summary([run1, run2], [])
        subject = mock_send.call_args[0][0]
        assert "March 2026" in subject

    def test_only_failed_runs_no_successful_runs(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        failed = _make_run(status="FAILED")
        _make_mailer().send_monthly_summary([], [], failed_runs=[failed])
        mock_send.assert_called_once()
        plain = mock_send.call_args[0][1]
        assert "FAILED" in plain


# ---------------------------------------------------------------------------
# Tests: send_funding_alert
# ---------------------------------------------------------------------------


def _make_funding(
    exchange: str = "T212",
    required: str = "1500",
    available: str = "0",
    margin: str = "1",
    runs: int = 1,
) -> ExchangeFunding:
    """Build an ExchangeFunding for send_funding_alert tests."""
    return ExchangeFunding(
        exchange=exchange,
        required_czk=Decimal(required),
        available_czk=Decimal(available),
        margin=Decimal(margin),
        runs=runs,
    )


class TestSendFundingAlert:
    def test_low_event_subject_mentions_low_funds(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert([_make_funding()], event="low")
        subject = mock_send.call_args[0][0]
        assert "low" in subject.lower()

    def test_skipped_event_subject_says_skipped(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert([_make_funding()], event="skipped")
        subject = mock_send.call_args[0][0]
        assert "skipped" in subject.lower()

    def test_skipped_event_explains_nothing_was_bought(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert([_make_funding()], event="skipped")
        html = mock_send.call_args[0][2]
        assert "No orders were placed" in html

    def test_recovered_event_subject_is_positive(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        funded = _make_funding(available="5000")
        _make_mailer().send_funding_alert([funded], event="recovered")
        subject = mock_send.call_args[0][0]
        assert "topped up" in subject.lower()

    def test_plain_contains_exchange_name(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert([_make_funding(exchange="T212")])
        plain = mock_send.call_args[0][1]
        assert "T212" in plain

    def test_plain_contains_shortfall(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert(
            [_make_funding(required="1500", available="1000")]
        )
        plain = mock_send.call_args[0][1]
        assert "500.00" in plain

    def test_html_contains_exchange_name(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert([_make_funding(exchange="COINMATE")])
        html = mock_send.call_args[0][2]
        assert "COINMATE" in html

    def test_html_highlights_the_shortfall_in_red(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert([_make_funding()])
        html = mock_send.call_args[0][2]
        assert "#dc2626" in html

    def test_mail_type_is_balance_alert(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert([_make_funding()])
        assert mock_send.call_args.kwargs["mail_type"] == "balance_alert"

    def test_period_encodes_short_exchanges(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert(
            [_make_funding(exchange="COINMATE"), _make_funding(exchange="T212")]
        )
        period = mock_send.call_args.kwargs.get("period")
        assert period is not None
        assert Mail.parse_alert_period(period) == {"T212", "COINMATE"}

    def test_recovery_period_records_no_short_exchanges(
        self, mocker: MockerFixture
    ) -> None:
        """A recovery mail must clear the set, so it is only ever sent once."""
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert(
            [_make_funding(available="5000")], event="recovered"
        )
        period = mock_send.call_args.kwargs.get("period")
        assert Mail.parse_alert_period(period) == set()

    def test_multiple_exchanges_in_plain(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert(
            [_make_funding(exchange="T212"), _make_funding(exchange="COINMATE")]
        )
        plain = mock_send.call_args[0][1]
        assert "T212" in plain
        assert "COINMATE" in plain

    def test_html_formats_thousands_with_nbsp(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_funding_alert([_make_funding(available="4567.89")])
        html = mock_send.call_args[0][2]
        assert "4\u00a0567.89" in html


# ---------------------------------------------------------------------------
# Tests: send_funding_alert – QR / top-up section
# ---------------------------------------------------------------------------


class TestSendFundingAlertTopupSection:
    """Tests for the deposit QR code and top-up section of send_funding_alert."""

    def _make_mailer_with_deposit(
        self,
        *,
        t212_account: str | None = None,
        t212_vs: str | None = None,
        coinmate_account: str | None = None,
        coinmate_vs: str | None = None,
    ) -> Mailer:
        return _make_mailer(
            t212_deposit_account=t212_account,
            t212_deposit_vs=t212_vs,
            coinmate_deposit_account=coinmate_account,
            coinmate_deposit_vs=coinmate_vs,
        )

    def test_extra_images_contains_qr_when_deposit_config_present(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        mailer = self._make_mailer_with_deposit(
            t212_account="19-123456789/0800", t212_vs="12345"
        )
        mocker.patch("core.mailer.make_spd_qr", return_value=b"PNG")
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        mailer.send_funding_alert([_make_funding(exchange="T212")])

        extra_images = mock_send.call_args.kwargs.get("extra_images")
        assert extra_images is not None
        assert "qr_T212" in extra_images

    def test_extra_images_is_none_when_no_deposit_config(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        mailer = self._make_mailer_with_deposit()  # all None
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        mailer.send_funding_alert([_make_funding(exchange="T212")])

        extra_images = mock_send.call_args.kwargs.get("extra_images")
        assert extra_images is None

    def test_topup_section_in_html_when_deposit_config_present(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        mailer = self._make_mailer_with_deposit(
            t212_account="19-123456789/0800", t212_vs="12345"
        )
        mocker.patch("core.mailer.make_spd_qr", return_value=b"PNG")
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        mailer.send_funding_alert([_make_funding(exchange="T212")])

        html = mock_send.call_args[0][2]
        assert "Suggested top-up:" in html
        assert "19-123456789/0800" in html
        assert "12345" in html

    def test_topup_section_absent_when_no_deposit_config(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        mailer = self._make_mailer_with_deposit()  # all None
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        mailer.send_funding_alert([_make_funding(exchange="T212")])

        html = mock_send.call_args[0][2]
        # "Suggested top-up:" only appears inside an actual topup card
        assert "Suggested top-up:" not in html

    def test_funded_exchange_gets_no_topup_card(self, mocker: MockerFixture) -> None:
        """A recovery mail lists the exchange but has nothing to ask for."""
        mock_send = mocker.patch.object(Mailer, "_send")
        mailer = self._make_mailer_with_deposit(
            t212_account="19-123456789/0800", t212_vs="12345"
        )
        mock_qr = mocker.patch("core.mailer.make_spd_qr", return_value=b"PNG")
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        mailer.send_funding_alert(
            [_make_funding(exchange="T212", available="5000")], event="recovered"
        )

        mock_qr.assert_not_called()

    def test_suggested_amount_covers_gap_plus_30_days(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        mailer = self._make_mailer_with_deposit(
            t212_account="19-123456789/0800", t212_vs="12345"
        )
        mock_qr = mocker.patch("core.mailer.make_spd_qr", return_value=b"PNG")
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        # shortfall 333 + 4 runs * 333 = 1665 -> ceil to nearest 100 = 1700
        mailer.send_funding_alert(
            [_make_funding(exchange="T212", required="333", available="0")]
        )

        _, _, amount = mock_qr.call_args[0]
        assert amount == 1700.0

    def test_suggested_amount_exact_multiple_of_100_not_bumped(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        mailer = self._make_mailer_with_deposit(
            t212_account="19-123456789/0800", t212_vs="12345"
        )
        mock_qr = mocker.patch("core.mailer.make_spd_qr", return_value=b"PNG")
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        # shortfall 200 + 4 runs * 200 = 1000 exactly
        mailer.send_funding_alert(
            [_make_funding(exchange="T212", required="200", available="0")]
        )

        _, _, amount = mock_qr.call_args[0]
        assert amount == 1000.0

    def test_both_exchanges_generate_separate_qr_codes(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        mailer = self._make_mailer_with_deposit(
            t212_account="19-123456789/0800",
            t212_vs="12345",
            coinmate_account="987654321/2060",
            coinmate_vs="99999",
        )
        mock_qr = mocker.patch("core.mailer.make_spd_qr", return_value=b"PNG")
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        mailer.send_funding_alert(
            [_make_funding(exchange="T212"), _make_funding(exchange="COINMATE")]
        )

        extra_images = mock_send.call_args.kwargs.get("extra_images")
        assert extra_images is not None
        assert "qr_T212" in extra_images
        assert "qr_COINMATE" in extra_images
        assert mock_qr.call_count == 2

    def test_unknown_exchange_skips_qr_generation(self, mocker: MockerFixture) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        mailer = self._make_mailer_with_deposit()  # all None
        mock_qr = mocker.patch("core.mailer.make_spd_qr", return_value=b"PNG")
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        mailer.send_funding_alert([_make_funding(exchange="KRAKEN")])

        mock_qr.assert_not_called()
        extra_images = mock_send.call_args.kwargs.get("extra_images")
        assert extra_images is None

    def test_partial_deposit_config_only_generates_qr_for_configured_exchange(
        self, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        # Only T212 has deposit config; COINMATE does not
        mailer = self._make_mailer_with_deposit(
            t212_account="19-123456789/0800", t212_vs="12345"
        )
        mock_qr = mocker.patch("core.mailer.make_spd_qr", return_value=b"PNG")
        mocker.patch("core.mailer.runs_in_next_days", return_value=4)

        mailer.send_funding_alert(
            [_make_funding(exchange="T212"), _make_funding(exchange="COINMATE")]
        )

        assert mock_qr.call_count == 1
        extra_images = mock_send.call_args.kwargs.get("extra_images")
        assert extra_images is not None
        assert "qr_T212" in extra_images
        assert "qr_COINMATE" not in extra_images


# ---------------------------------------------------------------------------
# Tests: send_btc_withdrawal_confirmation
# ---------------------------------------------------------------------------

_LONG_ADDR = "bc1qxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"  # 39 chars > 20
_SHORT_ADDR = "bc1qshort"  # 9 chars <= 20


@pytest.fixture
def withdrawal() -> BtcWithdrawal:
    return BtcWithdrawal(
        exchange_withdrawal_id=17751183,
        amount=Decimal("0.00123"),
        fee=Decimal("0.0001"),
        fee_czk=Decimal("250.00"),
        amount_czk=Decimal("3075.00"),
        currency="BTC",
        status="CREATED",
        transfer_type="WITHDRAWAL",
        destination_address=_LONG_ADDR,
        exchange_timestamp=datetime(2026, 3, 8, 10, 30, tzinfo=timezone.utc),
    )


class TestSendBtcWithdrawalConfirmation:
    def test_subject_contains_btc_withdrawal(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        subject = mock_send.call_args[0][0]
        assert "BTC withdrawal" in subject

    def test_mail_type_is_btc_withdrawal_confirmation(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        assert mock_send.call_args.kwargs["mail_type"] == "btc_withdrawal_confirmation"

    def test_long_address_shortened(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        plain = mock_send.call_args[0][1]
        expected_short = _LONG_ADDR[:8] + "\u2026" + _LONG_ADDR[-8:]
        assert expected_short in plain

    def test_short_address_not_shortened(self, mocker: MockerFixture) -> None:
        short_withdrawal = BtcWithdrawal(
            exchange_withdrawal_id=17751183,
            amount=Decimal("0.00123"),
            fee=Decimal("0.0001"),
            fee_czk=Decimal("250.00"),
            amount_czk=Decimal("3075.00"),
            currency="BTC",
            status="CREATED",
            transfer_type="WITHDRAWAL",
            destination_address=_SHORT_ADDR,
            exchange_timestamp=datetime(2026, 3, 8, 10, 30, tzinfo=timezone.utc),
        )
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(short_withdrawal)
        plain = mock_send.call_args[0][1]
        assert _SHORT_ADDR in plain
        assert "\u2026" not in plain

    def test_plain_text_contains_amount_btc(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        plain = mock_send.call_args[0][1]
        assert "0.00123 BTC" in plain

    def test_plain_text_contains_fee_czk(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        plain = mock_send.call_args[0][1]
        assert "250" in plain

    def test_plain_text_contains_exchange_id(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        plain = mock_send.call_args[0][1]
        assert "17751183" in plain

    def test_html_contains_amount_btc(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        html = mock_send.call_args[0][2]
        assert "0.00123" in html

    def test_html_contains_amount_czk(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        html = mock_send.call_args[0][2]
        # round(3075.00) = 3075 → f"{3075:_}" = "3_075" → "3\u00a0075"
        assert "3\u00a0075" in html

    def test_html_contains_threshold(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        html = mock_send.call_args[0][2]
        assert "500" in html  # threshold 500000 is in html

    def test_threshold_formatted_with_nbsp(
        self, withdrawal: BtcWithdrawal, mocker: MockerFixture
    ) -> None:
        mock_send = mocker.patch.object(Mailer, "_send")
        _make_mailer().send_btc_withdrawal_confirmation(withdrawal)
        html = mock_send.call_args[0][2]
        # 500_000 → "500\u00a0000"
        assert "500\u00a0000" in html
