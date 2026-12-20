# Standard library
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from html import escape
import math
import os
import smtplib
import ssl
from string import Template
import traceback as tb
from typing import Any, Dict, List, Literal, Optional

# Third-party
from croniter import croniter

# Local
from core.db.btc_withdrawals import BtcWithdrawal
from core.db.mails import Mail
from core.db.orders import Order
from core.db.runs import Run
from core.funding import ExchangeFunding, OneTimeFundingCheck
from core.log import log
from core.qr import make_spd_qr
from core.settings import UserSettings, settings
from core.utils import runs_in_next_days
from core.warnings import (
    _FEE_RATIO_THRESHOLD,
    _FX_DRIFT_THRESHOLD,
    _SLIPPAGE_THRESHOLD,
    compute_warnings,
)

__all__ = ["_FEE_RATIO_THRESHOLD", "_FX_DRIFT_THRESHOLD", "_SLIPPAGE_THRESHOLD"]

_TEMPLATE_DIR = os.path.join(os.path.dirname(__file__), "templates", "emails")
_ASSETS_DIR = os.path.join(os.path.dirname(__file__), "assets")

FundingEvent = Literal["skipped", "low", "recovered"]


class Mailer:
    """Sends alert emails for investment lifecycle events."""

    def __init__(self, user_settings: UserSettings) -> None:
        """Initialize with per-user settings; mail server config from system env."""
        self.my_mail: str = settings.my_mail
        self.mail_recipient: str = user_settings.mail_recipient
        self.mail_host: str = settings.mail_host
        self.mail_port: int = settings.mail_port
        self.mail_password: str = settings.mail_password
        self._user_settings: UserSettings = user_settings

    @staticmethod
    def _load_template(name: str) -> Template:
        """Load an HTML email template by filename from the templates/emails directory."""
        path = os.path.join(_TEMPLATE_DIR, name)
        with open(path, "r", encoding="utf-8") as f:
            return Template(f.read())

    def _send(
        self,
        subject: str,
        plain: str,
        html: str,
        mail_type: str,
        period: Optional[str] = None,
        extra_images: Optional[Dict[str, bytes]] = None,
    ) -> None:
        """Send a multipart email (plain-text + HTML + inline logo) via SMTP_SSL, then persist to DB. Logs and re-raises on failure."""
        # multipart/related wraps HTML + inline image together
        msg = MIMEMultipart("related")
        msg["From"] = self.my_mail
        msg["To"] = self.mail_recipient
        msg["Subject"] = subject

        # multipart/alternative carries plain-text fallback + HTML
        alt = MIMEMultipart("alternative")
        msg.attach(alt)
        alt.attach(MIMEText(plain, "plain"))
        alt.attach(MIMEText(html, "html"))

        # Inline logo attached with Content-ID so templates can reference cid:logo
        logo_path = os.path.join(_ASSETS_DIR, "logo_white.png")
        with open(logo_path, "rb") as f:
            logo = MIMEImage(f.read(), "png")
        logo.add_header("Content-ID", "<logo>")
        logo.add_header("Content-Disposition", "inline", filename="logo.png")
        msg.attach(logo)

        # Optional extra inline images (e.g. QR codes) keyed by Content-ID
        for cid, data in (extra_images or {}).items():
            img = MIMEImage(data, "png")
            img.add_header("Content-ID", f"<{cid}>")
            img.add_header("Content-Disposition", "inline", filename=f"{cid}.png")
            msg.attach(img)

        context = ssl.create_default_context()
        try:
            with smtplib.SMTP_SSL(
                self.mail_host, self.mail_port, context=context, timeout=20
            ) as server:
                server.login(self.my_mail, self.mail_password)
                server.send_message(msg)
                log.info(f"Email sent: {subject}")
        except Exception as e:
            log.error(f"SMTP error: {repr(e)}")
            raise

        Mail(
            type=mail_type,
            subject=subject,
            period=period,
            user_id=self._user_settings.user_id,
        ).post_to_db()

    def send_investment_confirmation(
        self,
        run: Run,
        orders: List[Order],
        cash_distribution: Dict[str, Decimal],
        multipliers: Dict[str, Decimal],
    ) -> None:
        """Send the email reporting an investment run's outcome.

        A run whose orders were all accepted gets the green confirmation. As soon as
        an exchange rejected any order the subject, heading and body say so, naming
        each instrument that was not bought and the exchange's reason — a rejected
        order must never be reported as a completed investment.
        """
        order_map: Dict[str, Order] = {o.t212_ticker: o for o in orders}
        failed: List[Order] = [o for o in orders if o.failed_at_placement]
        failed_tickers = {o.t212_ticker for o in failed}

        total_orders = len(orders)
        planned_czk = sum(cash_distribution.values(), Decimal("0"))
        placed_czk = sum(
            (czk for t, czk in cash_distribution.items() if t not in failed_tickers),
            Decimal("0"),
        )

        is_one_time = run.investment_type == "one_time"
        label = "One-time investment" if is_one_time else "Investment"
        heading_label = "One-Time Investment" if is_one_time else "Investment"

        if not failed:
            heading = f"{heading_label} Complete"
            subject = f"✅ [auto-invest] {label} complete"
            first_line = (
                "One-time investment complete."
                if is_one_time
                else "Investment run complete."
            )
            mail_type = "investment_confirmation"
        elif len(failed) == total_orders:
            heading = f"{heading_label} Failed"
            subject = (
                f"🔴 [auto-invest] {label} failed: "
                f"all {total_orders} orders rejected"
            )
            first_line = (
                f"{label} failed: all {total_orders} orders were rejected. "
                "Nothing was bought."
            )
            mail_type = "investment_incomplete"
        else:
            heading = f"{heading_label} Incomplete"
            subject = (
                f"⚠️ [auto-invest] {label} incomplete: "
                f"{len(failed)} of {total_orders} orders failed"
            )
            first_line = (
                f"{label} incomplete: {len(failed)} of {total_orders} orders "
                "were rejected and not bought."
            )
            mail_type = "investment_incomplete"

        def _czk(value: Decimal, places: int = 0) -> str:
            """Format a CZK amount with non-breaking-space thousand separators."""
            return f"{float(value):_.{places}f}".replace("_", "\u00a0")

        def _status_label(ticker: str) -> str:
            """Placement outcome shown per row; blank when no order is known."""
            order: Optional[Order] = order_map.get(ticker)
            if order is None:
                return "—"
            return "Failed" if order.failed_at_placement else "Placed"

        sorted_rows = sorted(cash_distribution.items(), key=lambda x: -x[1])

        # Plain text
        plain_lines = [
            first_line,
            "",
            f"Run ID:    {run.id}",
            f"Timestamp: {run.started_at.strftime('%Y-%m-%d %H:%M UTC')}",
        ]
        if failed:
            plain_lines.append(
                f"Placed CZK: {round(placed_czk)} of {round(planned_czk)} planned"
            )
            plain_lines += ["", "Not bought:"]
            for o in failed:
                amount = cash_distribution.get(o.t212_ticker, o.total_czk)
                plain_lines.append(
                    f"  {o.t212_ticker:<12} {float(amount):>10.2f} CZK  {o.failure_reason}"
                )
        else:
            plain_lines.append(f"Total CZK: {round(planned_czk)}")
        plain_lines += [
            "",
            f"{'Ticker':<12} {'CZK':>10} {'Multiplier':>12} {'Exchange':>10} {'Status':>8}",
            f"{'-' * 55}",
        ]
        for ticker, czk in sorted_rows:
            mult_f = float(multipliers.get(ticker, Decimal("1")))
            order = order_map.get(ticker)
            exchange_plain: str = order.exchange if order else ""
            plain_lines.append(
                f"{ticker:<12} {float(czk):>10.2f} {mult_f:>12.2f} {exchange_plain:>10} "
                f"{_status_label(ticker):>8}"
            )

        # HTML rows
        row_html = []
        for i, (ticker, czk) in enumerate(sorted_rows):
            mult_f = float(multipliers.get(ticker, Decimal("1")))
            order = order_map.get(ticker)
            exchange: str = order.exchange if order else "—"
            is_failed = ticker in failed_tickers
            bg = "#fef2f2" if is_failed else ("#f8faff" if i % 2 == 0 else "#ffffff")
            mult_color = "#16a34a" if mult_f > 1.0 else "#1e293b"
            status_style = (
                "color:#b91c1c;font-weight:700;" if is_failed else "color:#6b7280;"
            )
            row_html.append(
                f'<tr style="background-color:{bg};">'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;font-weight:600;">{escape(ticker)}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;text-align:right;">{_czk(czk, 2)}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:{mult_color};text-align:right;font-weight:600;">{mult_f:.2f}×</td>'
                f'<td style="padding:10px 14px;font-size:12px;color:#6b7280;text-align:right;">{exchange}</td>'
                f'<td style="padding:10px 14px;font-size:12px;text-align:right;{status_style}">{_status_label(ticker)}</td>'
                f"</tr>"
            )

        # Failure banner: which instruments were not bought, and why
        status_banner = ""
        if failed:
            banner_title = (
                f"All {total_orders} orders were rejected. Nothing was bought."
                if len(failed) == total_orders
                else f"{len(failed)} of {total_orders} orders were rejected and not bought."
            )
            failed_rows = "".join(
                "<tr>"
                f'<td style="padding:3px 12px 3px 0;font-size:13px;color:#7f1d1d;font-weight:600;">{escape(o.t212_ticker)}</td>'
                f'<td style="padding:3px 12px 3px 0;font-size:13px;color:#7f1d1d;text-align:right;white-space:nowrap;">'
                f"{_czk(cash_distribution.get(o.t212_ticker, o.total_czk), 2)}\u00a0CZK</td>"
                f'<td style="padding:3px 0;font-size:13px;color:#7f1d1d;">{escape(o.failure_reason)}</td>'
                "</tr>"
                for o in failed
            )
            status_banner = (
                '<tr><td style="padding:28px 40px 0;">'
                '<div style="background-color:#fef2f2;border-left:4px solid #dc2626;border-radius:4px;padding:16px 20px;">'
                f'<p style="margin:0 0 10px;font-size:13px;font-weight:700;color:#b91c1c;">{banner_title}</p>'
                f'<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;">{failed_rows}</table>'
                "</div></td></tr>"
            )

        total_note = (
            f'<p style="margin:4px 0 0;font-size:11px;color:#93c5fd;">of {_czk(Decimal(round(planned_czk)))} CZK planned</p>'
            if failed
            else ""
        )

        run_id_short = str(run.id)[:8] + "…" if run.id else "—"
        html = self._load_template("investment_confirmation.html").substitute(
            heading=heading,
            run_id_short=run_id_short,
            timestamp=run.started_at.strftime("%Y-%m-%d %H:%M UTC"),
            date_label=run.started_at.strftime("%B %-d, %Y"),
            status_banner=status_banner,
            total_label="Placed" if failed else "Total Invested",
            total_czk=_czk(Decimal(round(placed_czk))),
            total_note=total_note,
            order_rows="\n".join(row_html),
        )

        self._send(
            subject,
            "\n".join(plain_lines),
            html,
            mail_type=mail_type,
        )

    def send_btc_withdrawal_confirmation(self, withdrawal: BtcWithdrawal) -> None:
        """Send confirmation email after a successful BTC withdrawal."""
        addr = withdrawal.destination_address
        destination_short = addr[:8] + "…" + addr[-8:] if len(addr) > 20 else addr

        threshold_fmt = (
            f"{self._user_settings.portfolio.btc_withdrawal_treshold:_}".replace(
                "_", "\u00a0"
            )
        )

        plain_lines = [
            f"BTC balance exceeded {threshold_fmt} CZK threshold — auto-withdrawn to your wallet.",
            "",
            f"Amount:      {withdrawal.amount} BTC",
            f"Fee:         {withdrawal.fee} BTC",
            f"Fee CZK:     {round(float(withdrawal.fee_czk))} CZK",
            f"CZK Value:   {round(float(withdrawal.amount_czk))} CZK",
            f"Exchange ID: {withdrawal.exchange_withdrawal_id}",
            f"Timestamp:   {withdrawal.exchange_timestamp.strftime('%Y-%m-%d %H:%M UTC')}",
            f"Destination: {destination_short}",
        ]

        now = withdrawal.exchange_timestamp
        html = self._load_template("btc_withdrawal_confirmation.html").substitute(
            date_label=now.strftime("%B %-d, %Y"),
            amount_btc=str(withdrawal.amount),
            fee_btc=str(withdrawal.fee),
            fee_czk=f"{round(float(withdrawal.fee_czk)):_}".replace("_", "\u00a0"),
            amount_czk=f"{round(float(withdrawal.amount_czk)):_}".replace(
                "_", "\u00a0"
            ),
            exchange_id=str(withdrawal.exchange_withdrawal_id),
            timestamp=now.strftime("%Y-%m-%d %H:%M UTC"),
            destination_short=destination_short,
            destination_full=addr,
            threshold_czk=threshold_fmt,
        )

        self._send(
            "₿ [auto-invest] BTC withdrawal complete",
            "\n".join(plain_lines),
            html,
            mail_type="btc_withdrawal_confirmation",
        )

    def send_error_alert(
        self,
        error: Exception,
        run: Optional[Run] = None,
        banner_message: Optional[str] = None,
    ) -> None:
        """Send error alert email when an investment run fails.

        `banner_message` overrides the default headline, e.g. to say a one-time
        investment failed and will not be retried.
        """
        traceback_str = tb.format_exc()
        if banner_message is None:
            banner_message = (
                "An error occurred during the investment run."
                if run
                else "An unexpected error occurred."
            )

        # Plain text
        plain_lines = [banner_message, ""]
        if run:
            plain_lines += [
                f"Run ID:  {run.id}",
                f"Started: {run.started_at.strftime('%Y-%m-%d %H:%M UTC')}",
                "",
            ]
        plain_lines += [f"Error: {repr(error)}", "", "Traceback:", traceback_str]

        # HTML run context block
        if run:
            run_context_block = (
                "<tr><td style='padding:16px 40px 0;'>"
                "<table width='100%' cellpadding='0' cellspacing='0'><tr>"
                "<td width='50%' style='padding-right:8px;'>"
                "<div style='background-color:#eff6ff;border:1px solid #bfdbfe;border-radius:6px;padding:14px 16px;'>"
                "<p style='margin:0;font-size:11px;color:#6b7280;text-transform:uppercase;letter-spacing:1px;font-weight:600;'>Run ID</p>"
                f"<p style='margin:6px 0 0;font-size:12px;color:#1e3a8a;font-weight:700;word-break:break-all;'>{str(run.id)[:8]}…</p>"
                "</div></td>"
                "<td width='50%'>"
                "<div style='background-color:#eff6ff;border:1px solid #bfdbfe;border-radius:6px;padding:14px 16px;'>"
                "<p style='margin:0;font-size:11px;color:#6b7280;text-transform:uppercase;letter-spacing:1px;font-weight:600;'>Started</p>"
                f"<p style='margin:6px 0 0;font-size:12px;color:#1e3a8a;font-weight:700;'>{run.started_at.strftime('%Y-%m-%d %H:%M UTC')}</p>"
                "</div></td>"
                "</tr></table></td></tr>"
            )
        else:
            run_context_block = ""

        alert_dt = run.started_at if run else datetime.now(timezone.utc)
        html = self._load_template("error_alert.html").substitute(
            banner_message=banner_message,
            date_label=alert_dt.strftime("%B %-d, %Y"),
            run_context_block=run_context_block,
            error_repr=repr(error),
            traceback=traceback_str,
        )

        self._send(
            "🔴 [auto-invest] ERROR",
            "\n".join(plain_lines),
            html,
            mail_type="error_alert",
        )

    @staticmethod
    def _compute_warnings(orders: List[Order]) -> List[Dict[str, str]]:
        return compute_warnings(orders)

    def send_monthly_summary(
        self,
        runs: List[Run],
        orders: List[Order],
        failed_runs: Optional[List[Run]] = None,
    ) -> None:
        """Send monthly summary email with investment totals and any issues for the previous month."""
        all_runs = runs + (failed_runs or [])
        if not all_runs:
            return

        anchor_run = min(all_runs, key=lambda r: r.started_at)
        month_label = anchor_run.started_at.strftime("%B %Y")
        num_runs = len(runs)

        successful_orders = [
            o for o in orders if o.status not in ("FAILED", "CANCELLED", "UNKNOWN")
        ]
        ticker_totals: Dict[str, float] = {}
        for o in successful_orders:
            ticker_totals[o.t212_ticker] = ticker_totals.get(
                o.t212_ticker, 0.0
            ) + float(o.total_czk)
        total_czk = sum(ticker_totals.values())

        # Collect issues
        error_orders = [
            o
            for o in orders
            if o.status in ("FAILED", "CANCELLED", "UNKNOWN", "PARTIALLY_FILLED")
        ]
        _failed_runs = failed_runs or []

        # Collect warnings
        warnings = self._compute_warnings(successful_orders)

        # Plain text
        plain_lines = [
            f"Monthly summary for {month_label}",
            "",
            f"Investment runs: {num_runs}",
            f"Total CZK deployed: {round(total_czk)}",
            "",
            f"{'Ticker':<12} {'Total CZK':>12}",
            f"{'-' * 26}",
        ]
        for ticker, czk in sorted(ticker_totals.items(), key=lambda x: -x[1]):
            plain_lines.append(f"{ticker:<12} {czk:>12.2f}")

        plain_lines += ["", "--- Warnings ---"]
        if not warnings:
            plain_lines.append("No warnings.")
        else:
            for w in warnings:
                plain_lines.append(f"{w['ticker']} [{w['type']}]: {w['detail']}")

        plain_lines += ["", "--- Issues ---"]
        if not _failed_runs and not error_orders:
            plain_lines.append("No issues found.")
        else:
            for r in _failed_runs:
                plain_lines.append(
                    f"FAILED run {str(r.id)[:8]}… on {r.started_at.strftime('%Y-%m-%d')}: {r.error or 'no details'}"
                )
            for o in error_orders:
                plain_lines.append(
                    f"Order {o.t212_ticker} [{o.status}]: {o.error or 'no details'}"
                )

        # HTML ticker rows
        row_html = []
        for i, (ticker, czk) in enumerate(
            sorted(ticker_totals.items(), key=lambda x: -x[1])
        ):
            bg = "#f8faff" if i % 2 == 0 else "#ffffff"
            share = (czk / total_czk * 100) if total_czk else 0.0
            czk_str = f"{czk:_.2f}".replace("_", "\u00a0")
            row_html.append(
                f'<tr style="background-color:{bg};">'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;font-weight:600;">{ticker}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;text-align:right;">{czk_str}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:#6b7280;text-align:right;">{share:.1f}%</td>'
                f"</tr>"
            )

        # HTML warnings section
        if not warnings:
            warnings_section = (
                "<tr><td style='padding:0 40px 28px;'>"
                "<div style='background-color:#fffbeb;border:1px solid #fde68a;border-radius:6px;padding:16px 20px;display:flex;align-items:center;gap:10px;'>"
                "<span style='font-size:18px;'>&#9728;</span>"
                "<div>"
                "<p style='margin:0;font-size:13px;font-weight:700;color:#92400e;'>No warnings</p>"
                "<p style='margin:4px 0 0;font-size:12px;color:#78350f;'>Prices, fees, and FX rates all looked normal this month.</p>"
                "</div>"
                "</div>"
                "</td></tr>"
            )
        else:
            warn_rows = []
            for w in warnings:
                warn_rows.append(
                    f'<tr style="background-color:#fffbeb;">'
                    f'<td style="padding:10px 14px;font-size:12px;color:#b45309;font-weight:700;">{w["type"]}</td>'
                    f'<td style="padding:10px 14px;font-size:12px;color:#1e293b;">{w["ticker"]}</td>'
                    f'<td style="padding:10px 14px;font-size:12px;color:#6b7280;word-break:break-word;">{w["detail"]}</td>'
                    f"</tr>"
                )
            warnings_section = (
                "<tr><td style='padding:0 40px 28px;'>"
                "<h2 style='margin:0 0 14px;font-size:14px;color:#92400e;text-transform:uppercase;letter-spacing:1px;font-weight:700;'>Warnings</h2>"
                "<table width='100%' cellpadding='0' cellspacing='0' style='border-collapse:collapse;'>"
                "<thead><tr style='background-color:#fde68a;'>"
                "<th style='padding:10px 14px;text-align:left;font-size:12px;color:#78350f;font-weight:600;'>Type</th>"
                "<th style='padding:10px 14px;text-align:left;font-size:12px;color:#78350f;font-weight:600;'>Ticker</th>"
                "<th style='padding:10px 14px;text-align:left;font-size:12px;color:#78350f;font-weight:600;'>Detail</th>"
                "</tr></thead>"
                "<tbody>" + "\n".join(warn_rows) + "</tbody>"
                "</table>"
                "</td></tr>"
            )

        # HTML issues section
        if not _failed_runs and not error_orders:
            errors_section = (
                "<tr><td style='padding:0 40px 28px;'>"
                "<div style='background-color:#f0fdf4;border:1px solid #bbf7d0;border-radius:6px;padding:16px 20px;display:flex;align-items:center;gap:10px;'>"
                "<span style='font-size:18px;'>&#10003;</span>"
                "<div>"
                "<p style='margin:0;font-size:13px;font-weight:700;color:#15803d;'>No issues found</p>"
                "<p style='margin:4px 0 0;font-size:12px;color:#4ade80;color:#166534;'>All runs and orders completed successfully this month.</p>"
                "</div>"
                "</div>"
                "</td></tr>"
            )
        else:
            issue_rows = []
            for r in _failed_runs:
                date_str = r.started_at.strftime("%b %-d")
                run_id_short = str(r.id)[:8] + "…"
                detail = r.error or "expired without all orders filling"
                issue_rows.append(
                    f'<tr style="background-color:#fff7f7;">'
                    f'<td style="padding:10px 14px;font-size:12px;color:#991b1b;font-weight:700;">FAILED RUN</td>'
                    f'<td style="padding:10px 14px;font-size:12px;color:#1e293b;">{run_id_short} &middot; {date_str}</td>'
                    f'<td style="padding:10px 14px;font-size:12px;color:#6b7280;word-break:break-word;">{detail}</td>'
                    f"</tr>"
                )
            for o in error_orders:
                detail = o.error or "—"
                issue_rows.append(
                    f'<tr style="background-color:#fffbeb;">'
                    f'<td style="padding:10px 14px;font-size:12px;color:#b45309;font-weight:700;">{o.status}</td>'
                    f'<td style="padding:10px 14px;font-size:12px;color:#1e293b;">{o.t212_ticker}</td>'
                    f'<td style="padding:10px 14px;font-size:12px;color:#6b7280;word-break:break-word;">{detail}</td>'
                    f"</tr>"
                )
            errors_section = (
                "<tr><td style='padding:0 40px 28px;'>"
                "<h2 style='margin:0 0 14px;font-size:14px;color:#991b1b;text-transform:uppercase;letter-spacing:1px;font-weight:700;'>Issues</h2>"
                "<table width='100%' cellpadding='0' cellspacing='0' style='border-collapse:collapse;'>"
                "<thead><tr style='background-color:#fca5a5;'>"
                "<th style='padding:10px 14px;text-align:left;font-size:12px;color:#7f1d1d;font-weight:600;'>Type</th>"
                "<th style='padding:10px 14px;text-align:left;font-size:12px;color:#7f1d1d;font-weight:600;'>Item</th>"
                "<th style='padding:10px 14px;text-align:left;font-size:12px;color:#7f1d1d;font-weight:600;'>Details</th>"
                "</tr></thead>"
                "<tbody>" + "\n".join(issue_rows) + "</tbody>"
                "</table>"
                "</td></tr>"
            )

        html = self._load_template("monthly_summary.html").substitute(
            month_label=month_label,
            num_runs=num_runs,
            total_czk=f"{round(total_czk):_}".replace("_", "\u00a0"),
            ticker_rows="\n".join(row_html),
            warnings_section=warnings_section,
            errors_section=errors_section,
        )

        period = anchor_run.started_at.strftime("%Y-%m")
        self._send(
            f"[auto-invest] Monthly summary – {month_label}",
            "\n".join(plain_lines),
            html,
            mail_type="monthly_summary",
            period=period,
        )

    def send_funding_alert(
        self, statuses: List[ExchangeFunding], event: FundingEvent = "low"
    ) -> None:
        """Send a funding email covering every exchange in `statuses`.

        `event` selects the copy: an investment that was just abandoned ("skipped"),
        a warning about the next one ("low"), or a recovery notice ("recovered").
        """
        now = datetime.now(timezone.utc)
        date_label = now.strftime("%B %-d, %Y")

        if event == "skipped":
            subject = (
                "\u26a0\ufe0f [auto-invest] Investment skipped \u2014 not enough funds"
            )
            heading = "Investment Skipped"
            banner_title = "No orders were placed \u2014 one or more accounts could not cover this run."
            banner_body = (
                "Nothing was bought on either exchange, so the portfolio stays balanced. "
                "Top up below and the next scheduled run will invest in full."
            )
        elif event == "recovered":
            subject = "\u2705 [auto-invest] Funds topped up"
            heading = "Funds Restored"
            banner_title = (
                "Every account can cover the next scheduled investment again."
            )
            banner_body = "No action needed \u2014 the next run will invest in full."
        else:
            subject = "\u26a0\ufe0f [auto-invest] Funds running low"
            heading = "Funds Running Low"
            banner_title = (
                "One or more accounts cannot cover the next scheduled investment."
            )
            banner_body = (
                "The next run will be skipped entirely unless these accounts are "
                "topped up before it fires."
            )

        # Plain text
        plain_lines = [
            banner_title,
            "",
            f"{'Exchange':<12} {'Balance (CZK)':>14} {'Needed':>12} {'Short By':>12}",
            f"{'-' * 52}",
        ]
        for f in statuses:
            plain_lines.append(
                f"{f.exchange:<12} {f.available_czk:>14.2f} {f.needed_czk:>12.2f}"
                f" {f.shortfall_czk:>12.2f}"
            )

        # HTML rows
        row_html = []
        for i, f in enumerate(statuses):
            bg = "#f8faff" if i % 2 == 0 else "#ffffff"
            # Decimal.__format__ has no "_" grouping option, so format as float
            bal_str = f"{float(f.available_czk):_.2f}".replace("_", "\u00a0")
            needed_str = f"{float(f.needed_czk):_.2f}".replace("_", "\u00a0")
            short_str = f"{float(f.shortfall_czk):_.2f}".replace("_", "\u00a0")
            row_html.append(
                f'<tr style="background-color:{bg};">'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;font-weight:600;">{f.exchange}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;text-align:right;">{bal_str}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;text-align:right;">{needed_str}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:#dc2626;text-align:right;font-weight:700;">{short_str}</td>'
                f"</tr>"
            )

        # Build QR codes and topup section
        deposit_config: Dict[str, Dict[str, Optional[str]]] = {
            "T212": {
                "account": self._user_settings.t212_deposit_account,
                "vs": self._user_settings.t212_deposit_vs,
            },
            "COINMATE": {
                "account": self._user_settings.coinmate_deposit_account,
                "vs": self._user_settings.coinmate_deposit_vs,
            },
        }
        runs_30 = runs_in_next_days(self._user_settings.portfolio.invest_interval, 30)
        extra_images: Dict[str, bytes] = {}
        topup_cards: List[str] = []

        for f in statuses:
            exchange = f.exchange
            cfg = deposit_config.get(exchange, {})
            account = cfg.get("account")
            vs = cfg.get("vs")
            if not account or not vs or not f.is_short:
                continue
            # Clear the current gap and fund the next 30 days at this run's real cost
            target = f.shortfall_czk + runs_30 * f.per_run_czk
            suggested = math.ceil(target / 100) * 100
            cid = f"qr_{exchange}"
            extra_images[cid] = make_spd_qr(account, vs, float(suggested))
            suggested_str = f"{suggested:_.0f}".replace("_", "\u00a0")
            topup_cards.append(
                f'<table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:16px;background-color:#f8faff;border:1px solid #bfdbfe;border-radius:6px;">'
                f"<tr>"
                f'<td width="130" style="padding:16px 20px 16px 16px;vertical-align:middle;">'
                f'<img src="cid:{cid}" alt="QR {exchange}" width="110" height="110" style="display:block;" />'
                f"</td>"
                f'<td style="padding:16px 16px 16px 0;vertical-align:middle;">'
                f'<p style="margin:0;font-size:13px;font-weight:700;color:#1e3a8a;">{exchange}</p>'
                f'<p style="margin:6px 0 2px;font-size:12px;color:#374151;"><strong>Account:</strong> {account}</p>'
                f'<p style="margin:2px 0;font-size:12px;color:#374151;"><strong>Variable symbol:</strong> {vs}</p>'
                f'<p style="margin:6px 0 0;font-size:12px;color:#374151;"><strong>Suggested top-up:</strong> {suggested_str} CZK <span style="color:#6b7280;">(next 30 days)</span></p>'
                f"</td>"
                f"</tr>"
                f"</table>"
            )

        if topup_cards:
            topup_section = (
                "<tr><td style='padding:0 40px 28px;'>"
                "<h2 style='margin:0 0 14px;font-size:14px;color:#1e3a8a;text-transform:uppercase;letter-spacing:1px;font-weight:700;'>Top Up</h2>"
                + "\n".join(topup_cards)
                + "</td></tr>"
            )
        else:
            topup_section = ""

        html = self._load_template("balance_alert.html").substitute(
            date_label=date_label,
            heading=heading,
            banner_title=banner_title,
            banner_body=banner_body,
            alert_rows="\n".join(row_html),
            topup_section=topup_section,
        )

        self._send(
            subject,
            "\n".join(plain_lines),
            html,
            mail_type="balance_alert",
            period=Mail.build_alert_period(
                now, [f.exchange for f in statuses if f.is_short]
            ),
            extra_images=extra_images or None,
        )

    def send_pending_investment_expired(
        self, run: Run, statuses: List[OneTimeFundingCheck]
    ) -> None:
        """Send an email when a pending one-time investment gave up waiting on funds."""
        now = datetime.now(timezone.utc)
        date_label = now.strftime("%B %-d, %Y")

        subject = "⚠️ [auto-invest] One-time investment expired — never funded"
        heading = "One-Time Investment Expired"
        banner_title = (
            "Your one-time investment was never fully funded, so it was cancelled."
        )
        banner_body = (
            "No orders were placed. Place the investment again once you've topped up "
            "the accounts below."
        )

        plain_lines = [
            banner_title,
            "",
            f"{'Exchange':<12} {'Balance (CZK)':>14} {'Needed':>12} {'Short By':>12}",
            f"{'-' * 52}",
        ]
        for f in statuses:
            plain_lines.append(
                f"{f.exchange:<12} {f.available_czk:>14.2f} {f.needed_czk:>12.2f}"
                f" {f.shortfall_czk:>12.2f}"
            )

        row_html = []
        for i, f in enumerate(statuses):
            bg = "#f8faff" if i % 2 == 0 else "#ffffff"
            bal_str = f"{float(f.available_czk):_.2f}".replace("_", " ")
            needed_str = f"{float(f.needed_czk):_.2f}".replace("_", " ")
            short_str = f"{float(f.shortfall_czk):_.2f}".replace("_", " ")
            row_html.append(
                f'<tr style="background-color:{bg};">'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;font-weight:600;">{f.exchange}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;text-align:right;">{bal_str}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:#1e293b;text-align:right;">{needed_str}</td>'
                f'<td style="padding:10px 14px;font-size:13px;color:#dc2626;text-align:right;font-weight:700;">{short_str}</td>'
                f"</tr>"
            )

        html = self._load_template("balance_alert.html").substitute(
            date_label=date_label,
            heading=heading,
            banner_title=banner_title,
            banner_body=banner_body,
            alert_rows="\n".join(row_html),
            topup_section="",
        )

        self._send(
            subject,
            "\n".join(plain_lines),
            html,
            mail_type="pending_investment_expired",
            period=str(run.id),
        )


if __name__ == "__main__":
    from uuid import uuid4

    from core.db.users import UserRecord

    _cron_users = UserRecord.get_cron_users()
    if not _cron_users:
        raise SystemExit("No cron-enabled users found in DB")
    _user_settings = UserSettings.from_user(_cron_users[0])

    # ── Pick which emails to send ──────────────────────────────────────────
    SEND = {
        "investment_confirmation": False,
        "error_no_run": False,
        "error_with_run": False,
        "monthly_summary_clean": False,
        "monthly_summary_with_issues": False,
        "monthly_summary_real": False,  # fetch real dev DB data for the month below
        "balance_alert": False,
        "btc_withdrawal": True,
    }
    REAL_YEAR, REAL_MONTH = 2026, 3  # ← change to the month you want to test
    # ──────────────────────────────────────────────────────────────────────

    mailer = Mailer(_user_settings)
    run_id = uuid4()
    now = datetime.now(timezone.utc)

    dummy_run = Run(
        id=run_id,
        started_at=now,
        finished_at=now,
        status="FINISHED",
        invest_amount=Decimal("5000"),
        invest_interval="monthly",
        t212_default_weight=Decimal("90"),
        btc_default_weight=Decimal("10"),
        planned_total_czk=Decimal("5000"),
        total_orders=3,
        successful_orders=3,
        failed_orders=0,
        test=True,
    )

    def _make_order(
        ticker: str, total_czk: Decimal, exchange: str, multiplier: Decimal
    ) -> Order:
        """Build a minimal dummy Order for manual testing."""
        return Order(
            run_id=run_id,
            exchange=exchange,  # type: ignore[arg-type]
            instrument_type="CRYPTO" if ticker == "BTC" else "ETF",
            t212_ticker=ticker,
            yahoo_symbol=ticker,
            name=ticker,
            currency="CZK",
            side="BUY",
            order_type="MARKET",
            fx_rate=Decimal("1"),
            price=total_czk,
            quantity=Decimal("1"),
            total=total_czk,
            total_czk=total_czk,
            extended_hours=False,
            multiplier=multiplier,
            submitted_at=now,
            status="FILLED",
        )

    dummy_orders = [
        _make_order("VWCE", Decimal("3000"), "T212", Decimal("1")),
        _make_order("CSPX", Decimal("1500"), "T212", Decimal("1.2")),
        _make_order("BTC", Decimal("500"), "COINMATE", Decimal("1.5")),
    ]
    dummy_distribution: Dict[str, Decimal] = {
        o.t212_ticker: o.total_czk for o in dummy_orders
    }
    dummy_multipliers: Dict[str, Decimal] = {
        o.t212_ticker: o.multiplier for o in dummy_orders
    }

    dummy_run2 = Run(
        id=uuid4(),
        started_at=now,
        finished_at=now,
        status="FILLED",
        invest_amount=Decimal("5000"),
        invest_interval="monthly",
        t212_default_weight=Decimal("90"),
        btc_default_weight=Decimal("10"),
        planned_total_czk=Decimal("5000"),
        test=True,
    )

    if SEND["investment_confirmation"]:
        mailer.send_investment_confirmation(
            run=dummy_run,
            orders=dummy_orders,
            cash_distribution=dummy_distribution,
            multipliers=dummy_multipliers,
        )
        print("1. send_investment_confirmation sent — check inbox")

    if SEND["error_no_run"]:
        try:
            raise ValueError("Something went badly wrong (no run context)")
        except Exception as e:
            mailer.send_error_alert(e)
        print("2. send_error_alert (no run) sent — check inbox")

    if SEND["error_with_run"]:
        try:
            raise RuntimeError("DB insert failed unexpectedly")
        except Exception as e:
            mailer.send_error_alert(e, run=dummy_run)
        print("3. send_error_alert (with run) sent — check inbox")

    dummy_failed_run = Run(
        id=uuid4(),
        started_at=now,
        finished_at=now,
        status="FAILED",
        invest_amount=Decimal("5000"),
        invest_interval="monthly",
        t212_default_weight=Decimal("90"),
        btc_default_weight=Decimal("10"),
        error="Order placement timed out after 14 days",
        test=True,
    )
    dummy_failed_order = _make_order("IWDA", Decimal("800"), "T212", Decimal("1"))
    dummy_failed_order.status = "FAILED"  # type: ignore[assignment]
    dummy_failed_order.error = "Insufficient funds"

    if SEND["monthly_summary_clean"]:
        mailer.send_monthly_summary(
            runs=[dummy_run, dummy_run2],
            orders=dummy_orders * 2,
        )
        print("4. send_monthly_summary (clean) sent — check inbox")

    if SEND["monthly_summary_with_issues"]:
        mailer.send_monthly_summary(
            runs=[dummy_run, dummy_run2],
            orders=dummy_orders * 2 + [dummy_failed_order],
            failed_runs=[dummy_failed_run],
        )
        print("5. send_monthly_summary (with issues) sent — check inbox")

    if SEND["monthly_summary_real"]:
        real_runs: List[Run] = Run.get_runs_for_period(REAL_YEAR, REAL_MONTH)
        real_failed_runs: List[Run] = Run.get_failed_runs_for_period(
            REAL_YEAR, REAL_MONTH
        )
        if not real_runs and not real_failed_runs:
            print(
                f"6. No runs found for {REAL_YEAR}-{REAL_MONTH:02d} — nothing to send"
            )
        else:
            real_run_ids: List[str] = [str(r.id) for r in real_runs]
            real_orders: List[Order] = Order.get_orders_for_runs(real_run_ids)
            mailer.send_monthly_summary(real_runs, real_orders, real_failed_runs)
            print(
                f"6. send_monthly_summary (real {REAL_YEAR}-{REAL_MONTH:02d}) sent — check inbox"
            )

    if SEND["btc_withdrawal"]:
        from decimal import Decimal

        dummy_withdrawal = BtcWithdrawal(
            exchange_withdrawal_id=17751183,
            amount=Decimal("0.00123456"),
            fee=Decimal("0.00010000"),
            fee_czk=Decimal("63.50"),
            amount_czk=Decimal("7842.50"),
            currency="BTC",
            status="CREATED",
            transfer_type="WITHDRAWAL",
            destination_address="bc1qxy2kgdygjrsqtzq2n0yrf2493p83kkfjhx0wlh",
            exchange_timestamp=now,
        )
        mailer.send_btc_withdrawal_confirmation(dummy_withdrawal)
        print("8. send_btc_withdrawal_confirmation sent — check inbox")

    if SEND["balance_alert"]:
        _invest = Decimal(str(_user_settings.portfolio.invest_amount))
        _t212_weight = Decimal(str(_user_settings.portfolio.t212_weight))
        _btc_weight = Decimal(str(_user_settings.portfolio.btc_weight))
        _total_weight = _t212_weight + _btc_weight
        dummy_alerts: List[ExchangeFunding] = [
            ExchangeFunding(
                exchange="T212",
                required_czk=_invest * _t212_weight / _total_weight,
                available_czk=Decimal("120.00"),
            ),
            ExchangeFunding(
                exchange="COINMATE",
                required_czk=_invest * _btc_weight / _total_weight,
                available_czk=Decimal("40.00"),
            ),
        ]
        mailer.send_funding_alert(dummy_alerts, event="low")
        print("7. send_funding_alert sent — check inbox")
