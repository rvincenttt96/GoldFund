from __future__ import annotations

import fcntl
import logging
import os
import signal
import time
from datetime import datetime
from decimal import Decimal
from pathlib import Path

import yaml
from dotenv import load_dotenv

from app.database import Base, SessionLocal, engine
from app.live.fill import nudge_limit_price
from app.live.karamad_client import KaramadClient
from app.live.policy import order_only_queued, order_rejected
from app.live.sizing import (
    is_whitelisted,
    live_buy_budget_rial,
    meets_etf_min_notional,
    qty_for_budget,
    rotation_buy_budget_rial,
    toman_to_rial,
)
from app.live.notify import notify_ops
from app.live.store import LiveStore
from app.scheduler import MarketSchedule


PROJECT_ROOT = Path(__file__).resolve().parents[2]
load_dotenv(PROJECT_ROOT / ".env")

logger = logging.getLogger("wallex_gold.live")
STRATEGY_A = "RELATIVE_BUY_HOLD"
LIVE_LOCK_PATH = PROJECT_ROOT / "runtime_state" / "karamad_live.lock"


class _LiveProcessLock:
    """Exclusive lock so worker and manual_live_rotate never share one Chrome profile."""

    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("w", encoding="utf-8")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(
                "Another Karamad live process already holds karamad_live.lock"
            ) from exc
        self.handle.write(str(os.getpid()))
        self.handle.flush()

    def release(self) -> None:
        if self.handle is not None:
            try:
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            finally:
                self.handle.close()
                self.handle = None


def _configure_logging() -> None:
    log_dir = PROJECT_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    level = getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
    logging.basicConfig(
        level=level,
        format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(log_dir / "karamad_live_a.log", encoding="utf-8"),
        ],
    )


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}




class LiveStrategyAWorker:
    def __init__(self):
        self.store = LiveStore(SessionLocal)
        with (PROJECT_ROOT / "config" / "strategy_a_live.yaml").open("r", encoding="utf-8") as fh:
            self.cfg = yaml.safe_load(fh) or {}
        self.schedule = MarketSchedule.from_yaml(PROJECT_ROOT / "config" / "app.yaml")
        self.whitelist = list(self.cfg.get("whitelist") or [])
        self.anchor = str(self.cfg.get("anchor_symbol") or "عیار")
        capital = self.cfg.get("capital") or {}
        self.cap_rial = toman_to_rial(capital.get("max_toman", 50_000_000))
        if os.getenv("KARAMAD_MAX_TOMAN"):
            self.cap_rial = toman_to_rial(os.getenv("KARAMAD_MAX_TOMAN"))
        execution = self.cfg.get("execution") or {}
        self.confirm_seconds = float(
            os.getenv("KARAMAD_CONFIRM_SECONDS", execution.get("confirm_seconds", 2))
        )
        self.poll_seconds = float(execution.get("poll_seconds", 20))
        self.fill_attempts = max(1, int(execution.get("fill_attempts", 5)))
        self.fill_wait_seconds = float(execution.get("fill_wait_seconds", 45))
        self.fill_nudge_steps = max(1, int(execution.get("fill_nudge_steps", 4)))
        self.enabled = _env_bool("KARAMAD_LIVE_ENABLED", True)
        self.dry_run = _env_bool("KARAMAD_DRY_RUN", True)
        self.kill_path = PROJECT_ROOT / "runtime_state" / "LIVE_A_KILL"
        broker = self.cfg.get("broker") or {}
        self.client = KaramadClient(
            username=os.getenv("KARAMAD_USERNAME", "").strip(),
            password=os.getenv("KARAMAD_PASSWORD", "").strip(),
            login_url=broker.get("login_url", "https://karamad.ephoenix.ir/auth/login"),
            dashboard_url=broker.get(
                "dashboard_url", "https://karamad.ephoenix.ir/dashboard/premium/stock"
            ),
            artifact_dir=PROJECT_ROOT / "logs" / "live",
            user_data_dir=PROJECT_ROOT / "runtime_state" / "chrome-profile",
            confirm_seconds=self.confirm_seconds,
            headless=_env_bool("KARAMAD_HEADLESS", False),
        )
        self._stop = False

    def request_stop(self, *_args) -> None:
        self._stop = True

    def _kill_switch(self) -> bool:
        return self.kill_path.exists()

    def _in_active_window(self, now: datetime) -> bool:
        local = now.astimezone(self.schedule.timezone)
        if not self.schedule.is_working_day(local.date()):
            return False
        start = datetime.combine(local.date(), self.schedule.active_start, tzinfo=self.schedule.timezone)
        end = datetime.combine(local.date(), self.schedule.active_end, tzinfo=self.schedule.timezone)
        return start <= local < end

    def _should_keep_session(self, now: datetime) -> bool:
        local = now.astimezone(self.schedule.timezone)
        if not self.schedule.is_working_day(local.date()):
            return False
        open_status = datetime.combine(
            local.date(), self.schedule.open_status_time, tzinfo=self.schedule.timezone
        )
        close = datetime.combine(
            local.date(), self.schedule.active_end, tzinfo=self.schedule.timezone
        )
        return open_status <= local <= close

    def run_forever(self) -> None:
        Base.metadata.create_all(bind=engine)
        self.store.ensure_state()
        logger.info(
            "Live Strategy A worker started | dry_run=%s | cap_rial=%s | enabled=%s",
            self.dry_run,
            self.cap_rial,
            self.enabled,
        )
        if not self.client.username or not self.client.password:
            raise RuntimeError("KARAMAD_USERNAME / KARAMAD_PASSWORD are required in .env")

        while not self._stop:
            try:
                self._tick()
            except Exception:
                logger.exception("Live tick failed; paper bot is independent")
                try:
                    self.client.save_debug("tick_error")
                except Exception:
                    pass
                try:
                    self.client.close()
                except Exception:
                    pass
            time.sleep(self.poll_seconds)

        self.client.close()

    def _reload_live_settings(self) -> None:
        load_dotenv(PROJECT_ROOT / ".env", override=True)
        self.enabled = _env_bool("KARAMAD_LIVE_ENABLED", True)
        self.dry_run = _env_bool("KARAMAD_DRY_RUN", True)
        try:
            with (PROJECT_ROOT / "config" / "strategy_a_live.yaml").open("r", encoding="utf-8") as fh:
                self.cfg = yaml.safe_load(fh) or {}
            self.schedule = MarketSchedule.from_yaml(PROJECT_ROOT / "config" / "app.yaml")
        except Exception:
            logger.exception("reload live yaml failed")
        capital = self.cfg.get("capital") or {}
        if os.getenv("KARAMAD_MAX_TOMAN"):
            self.cap_rial = toman_to_rial(os.getenv("KARAMAD_MAX_TOMAN"))
        else:
            self.cap_rial = toman_to_rial(capital.get("max_toman", 50_000_000))
        execution = self.cfg.get("execution") or {}
        self.fill_attempts = max(1, int(execution.get("fill_attempts", self.fill_attempts)))
        self.fill_wait_seconds = float(execution.get("fill_wait_seconds", self.fill_wait_seconds))
        self.fill_nudge_steps = max(1, int(execution.get("fill_nudge_steps", self.fill_nudge_steps)))
        self.client.username = os.getenv("KARAMAD_USERNAME", "").strip()
        self.client.password = os.getenv("KARAMAD_PASSWORD", "").strip()

    def _tick(self) -> None:
        self._reload_live_settings()
        now = datetime.now(self.schedule.timezone)
        if not self.enabled or self._kill_switch():
            if self.client.driver is not None:
                self.client.close()
            return
        if not self._should_keep_session(now):
            if self.client.driver is not None:
                self.client.close()
            return

        self.client.ensure_dashboard()
        if not self._in_active_window(now):
            return

        state = self.store.get_state()
        if state["frozen"]:
            # Manual/ops freeze only — worker never auto-freezes after a sell.
            logger.warning("Live account frozen: %s", state["freeze_reason"])
            return

        awaiting = (state.get("details") or {}).get("awaiting_buy")
        if awaiting and (not state["current_symbol"] or state["current_units"] <= 0):
            self._resume_awaiting_buy(awaiting)
            return

        if not state["current_symbol"] or state["current_units"] <= 0:
            self._maybe_bootstrap()
            return

        pending_manual = (state.get("details") or {}).get("pending_manual_rotation")
        if pending_manual:
            self._execute_pending_manual_rotation(pending_manual)
            return

        for item in self.store.pending_rotations():
            self._execute_rotation(item)
            break

    def _maybe_bootstrap(self) -> None:
        today = datetime.now(self.schedule.timezone).date().isoformat()
        intent = f"BOOTSTRAP:{today}"
        order_id = self.store.claim_intent(
            intent,
            action="BOOTSTRAP_BUY",
            target_symbol=self.anchor,
            dry_run=self.dry_run,
        )
        if order_id is None:
            return
        try:
            balances = self.client.read_balances()
            power = int(balances.get("قدرت خرید سهام") or 0)
            budget = live_buy_budget_rial(buying_power_rial=power, cap_rial=self.cap_rial)
            quotes = self.store.latest_active_quotes()
            self.client.select_symbol(self.anchor)
            high, _low = self.client.read_threshold_prices()
            ask = int(high)
            if quotes.get(self.anchor, {}).get("best_ask"):
                ask = int(Decimal(str(quotes[self.anchor]["best_ask"])))
            qty = qty_for_budget(budget_rial=budget, price_rial=ask)
            if qty <= 0:
                self.store.update_order(
                    order_id,
                    status="SKIPPED",
                    error_message="BUDGET_TOO_SMALL",
                    details={"buying_power": power, "budget": str(budget), "ask": ask},
                )
                return
            if not is_whitelisted(self.anchor, self.whitelist):
                self.store.update_order(order_id, status="REJECTED", error_message="SYMBOL_NOT_WHITELISTED")
                return
            label, notif = self.client.place_limit(
                symbol=self.anchor,
                side="buy",
                price=ask,
                quantity=int(qty),
                actually_click=not self.dry_run,
            )
            if self.dry_run:
                self.store.update_order(
                    order_id,
                    status="DRY_RUN",
                    price=Decimal(ask),
                    quantity=qty,
                    notional_rial=qty * Decimal(ask),
                    broker_notification=notif,
                    details={"button": label, "buying_power": power, "budget": str(budget)},
                )
                notify_ops(
                    f"⚡️ DRY-RUN خرید اولیه Strategy A\n"
                    f"{self.anchor} | تعداد {qty} | قیمت {ask:,} ریال\n"
                    f"بودجه {int(budget):,} ریال"
                )
                return

            if order_rejected(notif):
                self.store.update_order(
                    order_id,
                    status="FAILED",
                    broker_notification=notif,
                    error_message=f"BOOTSTRAP_REJECTED:{notif}",
                    details={"button": label},
                )
                self.client.save_debug("bootstrap_rejected")
                notify_ops(f"Live A خرید اولیه رد شد: {notif}")
                return

            # Click happened — do not reclaim this intent for another click today.
            self.store.update_order(
                order_id,
                status="AWAITING_FILL",
                price=Decimal(ask),
                quantity=qty,
                notional_rial=qty * Decimal(ask),
                broker_notification=notif,
                details={
                    "button": label,
                    "buying_power": power,
                    "budget": str(budget),
                    "queued_toast": order_only_queued(notif),
                },
            )
            filled_qty = self.client.wait_until_bought(
                self.anchor, min_qty=max(1, int(qty * Decimal("0.9"))), timeout=90
            )
            if filled_qty is None or int(filled_qty) <= 0:
                try:
                    self.client.cancel_open_orders(self.anchor)
                except Exception:
                    logger.exception("bootstrap cancel_open_orders failed")
                self.store.update_order(
                    order_id,
                    status="FAILED",
                    error_message="BOOTSTRAP_NOT_FILLED",
                    broker_notification=notif,
                )
                self.client.save_debug("bootstrap_not_filled")
                notify_ops(
                    f"Live A خرید اولیه {self.anchor} به هسته رفت ولی پر نشد. "
                    f"هلدینگ ثبت نشد؛ سفارش‌های باز لغو شد."
                )
                return

            filled = Decimal(int(filled_qty))
            self.store.set_state(
                current_symbol=self.anchor,
                current_units=filled,
                last_signal_id=None,
                details={"cost_rial": int(filled * Decimal(ask)), "entry_price": int(ask)},
            )
            self.store.update_order(
                order_id,
                status="FILLED",
                quantity=filled,
                notional_rial=filled * Decimal(ask),
                broker_notification=notif,
                error_message=None,
            )
            notify_ops(
                f"⚡️ حساب واقعی | خرید اولیه Strategy A\n"
                f"{self.anchor} | تعداد {int(filled)} | قیمت {ask:,} ریال\n"
                f"بودجه {int(budget):,} ریال"
            )
        except Exception as exc:
            logger.exception("bootstrap failed")
            self.store.update_order(order_id, status="FAILED", error_message=str(exc))
            self.client.save_debug("bootstrap_error")

    def _cancel_quiet(self, symbol: str | None) -> None:
        if not symbol:
            return
        try:
            self.client.cancel_open_orders(symbol)
        except Exception:
            logger.exception("cancel_open_orders failed symbol=%s", symbol)

    def _mark_awaiting_buy(
        self,
        *,
        order_id: int,
        source_symbol: str,
        target_symbol: str,
        signal_id: int,
        sell_notional: Decimal,
        sell_qty: int,
        sell_price: int,
        sell_label: str | None,
        reason: str,
        broker_notification: str | None = None,
    ) -> None:
        """Cash after sell: block bootstrap and resume buy on the next tick (no freeze)."""
        self._cancel_quiet(target_symbol)
        self._cancel_quiet(source_symbol)
        awaiting = {
            "target_symbol": target_symbol,
            "source_symbol": source_symbol,
            "signal_id": signal_id,
            "order_id": order_id,
            "sell_notional": str(sell_notional),
            "sell_qty": sell_qty,
            "sell_price": sell_price,
            "sell_label": sell_label,
            "reason": reason,
        }
        self.store.set_state(
            frozen=False,
            freeze_reason=None,
            current_symbol=None,
            current_units=Decimal("0"),
            details={"awaiting_buy": awaiting},
        )
        self.store.update_order(
            order_id,
            status="AWAITING_FILL",
            broker_notification=broker_notification,
            error_message=reason,
            details={"phase": "BUY_RETRY", "awaiting_buy": awaiting},
        )

    def _clear_awaiting_buy_details(self) -> dict:
        state = self.store.get_state()
        details = dict(state.get("details") or {})
        details.pop("awaiting_buy", None)
        return details

    def _sell_with_retries(
        self,
        *,
        symbol: str,
        qty: int,
        base_price: int,
        order_id: int,
    ) -> tuple[bool, str | None, str | None, int]:
        """Cancel + nudge sell toward band low until inventory is flat."""
        last_label: str | None = None
        last_notif: str | None = None
        last_price = int(base_price)
        if self.dry_run:
            label, notif = self.client.place_limit(
                symbol=symbol,
                side="sell",
                price=last_price,
                quantity=qty,
                actually_click=False,
            )
            return True, label, notif, last_price

        for attempt in range(self.fill_attempts):
            self.client.select_symbol(symbol)
            high, low = self.client.read_threshold_prices()
            last_price = nudge_limit_price(
                side="sell",
                base=int(base_price),
                low=int(low),
                high=int(high),
                attempt=attempt,
                steps=self.fill_nudge_steps,
            )
            logger.info(
                "sell attempt %s/%s %s x%s @ %s (base=%s band=%s-%s)",
                attempt + 1,
                self.fill_attempts,
                symbol,
                qty,
                last_price,
                base_price,
                low,
                high,
            )
            last_label, last_notif = self.client.place_limit(
                symbol=symbol,
                side="sell",
                price=last_price,
                quantity=qty,
                actually_click=True,
            )
            if order_rejected(last_notif):
                self._cancel_quiet(symbol)
                continue
            self.store.update_order(
                order_id,
                status="AWAITING_FILL",
                broker_notification=last_notif,
                details={
                    "sell_button": last_label,
                    "phase": "SELL",
                    "attempt": attempt + 1,
                    "sell_price": last_price,
                },
            )
            if self.client.wait_until_sold(symbol, timeout=self.fill_wait_seconds):
                return True, last_label, last_notif, last_price
            self._cancel_quiet(symbol)
            time.sleep(1.5)
        return False, last_label, last_notif, last_price

    def _buy_with_retries(
        self,
        *,
        symbol: str,
        base_price: int,
        sell_notional: Decimal,
        order_id: int,
        sell_label: str | None = None,
    ) -> tuple[bool, Decimal, str | None, str | None, int, int]:
        """Cancel + nudge buy toward band high until holdings appear."""
        last_label: str | None = None
        last_notif: str | None = None
        last_price = int(base_price)
        last_qty = 0
        if self.dry_run:
            balances = self.client.read_balances()
            power = int(balances.get("قدرت خرید سهام") or 0)
            budget = rotation_buy_budget_rial(
                buying_power_rial=power, sell_notional_rial=sell_notional
            )
            last_qty = int(qty_for_budget(budget_rial=budget, price_rial=last_price))
            label, notif = self.client.place_limit(
                symbol=symbol,
                side="buy",
                price=last_price,
                quantity=max(1, last_qty),
                actually_click=False,
            )
            return True, Decimal(max(1, last_qty)), label, notif, last_price, power

        power = 0
        for attempt in range(self.fill_attempts):
            balances = self.client.read_balances()
            power = int(balances.get("قدرت خرید سهام") or 0)
            if power <= 0 and attempt == 0:
                time.sleep(5)
                balances = self.client.read_balances()
                power = int(balances.get("قدرت خرید سهام") or 0)
            self.client.select_symbol(symbol)
            high, low = self.client.read_threshold_prices()
            quotes = self.store.latest_active_quotes()
            ask = int(Decimal(str((quotes.get(symbol) or {}).get("best_ask") or base_price)))
            last_price = nudge_limit_price(
                side="buy",
                base=ask if ask > 0 else int(base_price),
                low=int(low),
                high=int(high),
                attempt=attempt,
                steps=self.fill_nudge_steps,
            )
            budget = rotation_buy_budget_rial(
                buying_power_rial=power, sell_notional_rial=sell_notional
            )
            last_qty = int(qty_for_budget(budget_rial=budget, price_rial=last_price))
            if last_qty <= 0 or not meets_etf_min_notional(qty=last_qty, price_rial=last_price):
                logger.warning(
                    "buy attempt %s skip: power=%s budget=%s qty=%s price=%s",
                    attempt + 1,
                    power,
                    budget,
                    last_qty,
                    last_price,
                )
                time.sleep(3)
                continue
            logger.info(
                "buy attempt %s/%s %s x%s @ %s (ask=%s band=%s-%s)",
                attempt + 1,
                self.fill_attempts,
                symbol,
                last_qty,
                last_price,
                ask,
                low,
                high,
            )
            last_label, last_notif = self.client.place_limit(
                symbol=symbol,
                side="buy",
                price=last_price,
                quantity=last_qty,
                actually_click=True,
            )
            if order_rejected(last_notif):
                self._cancel_quiet(symbol)
                continue
            self.store.update_order(
                order_id,
                status="AWAITING_FILL",
                broker_notification=last_notif,
                details={
                    "sell_button": sell_label,
                    "buy_button": last_label,
                    "phase": "BUY",
                    "attempt": attempt + 1,
                    "buy_price": last_price,
                },
            )
            filled = self.client.wait_until_bought(
                symbol,
                min_qty=max(1, int(Decimal(last_qty) * Decimal("0.9"))),
                timeout=self.fill_wait_seconds,
            )
            if filled is not None and int(filled) > 0:
                return True, Decimal(int(filled)), last_label, last_notif, last_price, power
            self._cancel_quiet(symbol)
            time.sleep(1.5)
        return False, Decimal(0), last_label, last_notif, last_price, power

    def _resume_awaiting_buy(self, awaiting: dict) -> None:
        target = str(awaiting.get("target_symbol") or "")
        source = str(awaiting.get("source_symbol") or "")
        order_id = int(awaiting.get("order_id") or 0)
        signal_id = int(awaiting.get("signal_id") or 0)
        sell_notional = Decimal(str(awaiting.get("sell_notional") or 0))
        sell_qty = int(awaiting.get("sell_qty") or 0)
        sell_price = int(awaiting.get("sell_price") or 0)
        sell_label = awaiting.get("sell_label")
        if not target or order_id <= 0 or sell_notional <= 0:
            logger.error("awaiting_buy payload incomplete: %s", awaiting)
            return
        if not is_whitelisted(target, self.whitelist):
            logger.error("awaiting_buy target not whitelisted: %s", target)
            return
        notify_ops(f"Live A ادامه خرید بعد از فروش: {source} → {target} (بدون فریز)")
        quotes = self.store.latest_active_quotes()
        base_ask = int(Decimal(str((quotes.get(target) or {}).get("best_ask") or 0))) or sell_price
        ok, filled_qty, buy_label, buy_notif, buy_price, _power = self._buy_with_retries(
            symbol=target,
            base_price=base_ask,
            sell_notional=sell_notional,
            order_id=order_id,
            sell_label=sell_label,
        )
        if not ok:
            self._mark_awaiting_buy(
                order_id=order_id,
                source_symbol=source,
                target_symbol=target,
                signal_id=signal_id,
                sell_notional=sell_notional,
                sell_qty=sell_qty,
                sell_price=sell_price,
                sell_label=sell_label,
                reason="BUY_RETRY_PENDING",
                broker_notification=buy_notif,
            )
            notify_ops(
                f"Live A هنوز خرید {target} پر نشده؛ قیمت را دوباره جابه‌جا می‌کنم. فریز نیست."
            )
            return
        details = self._clear_awaiting_buy_details()
        details.pop("pending_manual_rotation", None)
        details.update(
            {
                "cost_rial": int(filled_qty * Decimal(buy_price)),
                "entry_price": int(buy_price),
            }
        )
        self.store.set_state(
            current_symbol=target,
            current_units=filled_qty,
            last_signal_id=signal_id or None,
            frozen=False,
            freeze_reason=None,
            details=details,
        )
        self.store.update_order(
            order_id,
            status="FILLED",
            price=Decimal(buy_price),
            quantity=filled_qty,
            broker_notification=buy_notif,
            error_message=None,
            details={
                "sell_qty": sell_qty,
                "sell_price": sell_price,
                "buy_qty": int(filled_qty),
                "buy_price": buy_price,
                "sell_button": sell_label,
                "buy_button": buy_label,
                "resumed": True,
            },
        )
        notify_ops(
            f"⚡️ حساب واقعی | Rotation Strategy A (ادامه)\n"
            f"{source} → {target}\n"
            f"فروش {sell_qty} @ {sell_price:,} ریال | "
            f"خرید {int(filled_qty)} @ {buy_price:,} ریال"
        )

    def _clear_pending_manual_rotation(self) -> dict:
        state = self.store.get_state()
        details = dict(state.get("details") or {})
        details.pop("pending_manual_rotation", None)
        return details

    def _execute_pending_manual_rotation(self, pending: dict) -> None:
        """Run an approved catch-up rotation on the next open session."""
        source_symbol = str(pending.get("source_symbol") or "")
        target_symbol = str(pending.get("target_symbol") or "")
        signal_id = int(pending.get("signal_id") or 0)
        state = self.store.get_state()
        if state["current_symbol"] == target_symbol and state["current_units"] > 0:
            details = self._clear_pending_manual_rotation()
            self.store.set_state(details=details)
            logger.info("pending manual rotation already held %s", target_symbol)
            return
        if not source_symbol or not target_symbol:
            logger.error("pending manual rotation incomplete: %s", pending)
            return
        if state["current_symbol"] != source_symbol:
            logger.warning(
                "pending manual rotation skipped holding=%s source=%s",
                state["current_symbol"],
                source_symbol,
            )
            return
        intent = f"MANUAL_CATCHUP:{signal_id or target_symbol}"
        order_id = self.store.claim_intent(
            intent,
            signal_id=signal_id or None,
            action="MANUAL_SYNC",
            source_symbol=source_symbol,
            target_symbol=target_symbol,
            dry_run=self.dry_run,
        )
        if order_id is None:
            return
        cycle = self.store.latest_active_cycle()
        today = datetime.now(self.schedule.timezone).date()
        if (
            cycle is None
            or cycle.get("market_date") != today
            or not cycle.get("market_is_open")
        ):
            self.store.update_order(order_id, status="SKIPPED", error_message="QUOTE_STALE")
            logger.info("pending manual rotation waits for today's open-market cycle")
            return
        quotes = self.store.quotes_for_cycle(int(cycle["id"]))
        source_quote = quotes.get(source_symbol, {})
        target_quote = quotes.get(target_symbol, {})
        source_bid = source_quote.get("best_bid")
        target_ask = target_quote.get("best_ask")
        if source_bid is None or target_ask is None:
            self.store.update_order(order_id, status="SKIPPED", error_message="QUOTE_MISSING")
            return
        if source_quote.get("data_valid") is False or target_quote.get("data_valid") is False:
            self.store.update_order(order_id, status="SKIPPED", error_message="QUOTE_INVALID")
            logger.info("pending manual rotation waits for a valid open-market quote")
            return
        units = int(state["current_units"])
        sell_base = int(Decimal(str(source_bid)))
        buy_base = int(Decimal(str(target_ask)))
        sold, sell_label, sell_notif, sell_price_used = self._sell_with_retries(
            symbol=source_symbol,
            qty=units,
            base_price=sell_base,
            order_id=order_id,
        )
        if not sold:
            self.store.update_order(
                order_id,
                status="FAILED",
                broker_notification=sell_notif,
                error_message="SELL_NOT_FILLED_AFTER_RETRIES",
            )
            notify_ops(
                f"Live A فروش {source_symbol} برای چرخش جامانده پر نشد؛ هلدینگ سر جایش ماند."
            )
            return
        sell_notional = Decimal(units) * Decimal(sell_price_used)
        if not self.dry_run:
            details = dict(state.get("details") or {})
            details["awaiting_buy"] = {
                "target_symbol": target_symbol,
                "source_symbol": source_symbol,
                "signal_id": signal_id,
                "order_id": order_id,
                "sell_notional": str(sell_notional),
                "sell_qty": units,
                "sell_price": sell_price_used,
                "sell_label": sell_label,
                "reason": "MANUAL_SELL_FILLED_BUYING",
            }
            self.store.set_state(
                current_symbol=None,
                current_units=Decimal("0"),
                frozen=False,
                freeze_reason=None,
                details=details,
            )
        ok, filled_qty, buy_label, buy_notif, buy_price, _power = self._buy_with_retries(
            symbol=target_symbol,
            base_price=buy_base,
            sell_notional=sell_notional,
            order_id=order_id,
            sell_label=sell_label,
        )
        if not ok:
            self._mark_awaiting_buy(
                order_id=order_id,
                source_symbol=source_symbol,
                target_symbol=target_symbol,
                signal_id=signal_id,
                sell_notional=sell_notional,
                sell_qty=units,
                sell_price=sell_price_used,
                sell_label=sell_label,
                reason="MANUAL_SELL_OK_BUY_RETRY_PENDING",
                broker_notification=buy_notif,
            )
            return
        details = self._clear_pending_manual_rotation()
        details.pop("awaiting_buy", None)
        details.update(
            {
                "cost_rial": int(filled_qty * Decimal(buy_price)),
                "entry_price": int(buy_price),
            }
        )
        if not self.dry_run:
            self.store.set_state(
                current_symbol=target_symbol,
                current_units=filled_qty,
                last_signal_id=signal_id or None,
                frozen=False,
                freeze_reason=None,
                details=details,
            )
        self.store.update_order(
            order_id,
            status="DRY_RUN" if self.dry_run else "FILLED",
            price=Decimal(buy_price),
            quantity=filled_qty,
            broker_notification=buy_notif,
            error_message=None,
            details={
                "sell_qty": units,
                "sell_price": sell_price_used,
                "buy_qty": int(filled_qty),
                "buy_price": buy_price,
                "sell_button": sell_label,
                "buy_button": buy_label,
                "catchup": True,
            },
        )
        notify_ops(
            f"⚡️ حساب واقعی | چرخش جامانده Strategy A\n"
            f"{source_symbol} → {target_symbol}\n"
            f"فروش {units} @ {sell_price_used:,} ریال | "
            f"خرید {int(filled_qty)} @ {buy_price:,} ریال"
        )

    def _execute_rotation(self, item: dict) -> None:
        signal_id = int(item["signal_id"])
        cycle_id = int(item["cycle_id"])
        intent = f"SIGNAL:{signal_id}"
        source_id = item.get("source_fund_id")
        target_id = item.get("target_fund_id")
        source_symbol = self.store.symbol_for_fund_id(int(source_id)) if source_id else None
        target_symbol = self.store.symbol_for_fund_id(int(target_id)) if target_id else None
        order_id = self.store.claim_intent(
            intent,
            signal_id=signal_id,
            cycle_id=cycle_id,
            action="ROTATE",
            source_symbol=source_symbol,
            target_symbol=target_symbol,
            dry_run=self.dry_run,
        )
        if order_id is None:
            return
        state = self.store.get_state()
        sell_filled = False
        sell_notional = Decimal("0")
        sell_price_used = 0
        sell_label: str | None = None
        units = 0
        try:
            if not source_symbol or not target_symbol:
                self.store.update_order(order_id, status="REJECTED", error_message="MISSING_SYMBOL")
                return
            if not is_whitelisted(source_symbol, self.whitelist) or not is_whitelisted(
                target_symbol, self.whitelist
            ):
                self.store.update_order(order_id, status="REJECTED", error_message="SYMBOL_NOT_WHITELISTED")
                return
            if state["current_symbol"] != source_symbol:
                self.store.update_order(
                    order_id,
                    status="SKIPPED",
                    error_message="LIVE_HOLDING_MISMATCH",
                    details={
                        "live_symbol": state["current_symbol"],
                        "signal_source": source_symbol,
                    },
                )
                notify_ops(
                    f"Live A سیگنال Rotation نادیده گرفته شد: "
                    f"هلدینگ زنده {state['current_symbol']} ≠ {source_symbol}"
                )
                return
            quotes = self.store.quotes_for_cycle(cycle_id)
            source_quote = quotes.get(source_symbol, {})
            target_quote = quotes.get(target_symbol, {})
            source_bid = source_quote.get("best_bid")
            target_ask = target_quote.get("best_ask")
            if source_bid is None or target_ask is None:
                self.store.update_order(order_id, status="SKIPPED", error_message="QUOTE_MISSING")
                return
            if source_quote.get("data_valid") is False or target_quote.get("data_valid") is False:
                self.store.update_order(order_id, status="SKIPPED", error_message="QUOTE_INVALID")
                return
            units = int(state["current_units"])
            if units <= 0:
                self.store.update_order(order_id, status="SKIPPED", error_message="NO_LIVE_UNITS")
                return

            sell_base = int(Decimal(str(source_bid)))
            buy_base = int(Decimal(str(target_ask)))
            sold, sell_label, sell_notif, sell_price_used = self._sell_with_retries(
                symbol=source_symbol,
                qty=units,
                base_price=sell_base,
                order_id=order_id,
            )
            if not sold:
                self.store.update_order(
                    order_id,
                    status="FAILED",
                    broker_notification=sell_notif,
                    error_message="SELL_NOT_FILLED_AFTER_RETRIES",
                    details={
                        "sell_button": sell_label,
                        "held_symbol": source_symbol,
                        "held_units": units,
                        "attempts": self.fill_attempts,
                    },
                )
                self.client.save_debug(f"sell_not_filled_{signal_id}")
                notify_ops(
                    f"Live A فروش {source_symbol} بعد از {self.fill_attempts} بار جابه‌جایی قیمت پر نشد. "
                    f"هلدینگ سر جایش ماند."
                )
                return

            sell_notional = Decimal(units) * Decimal(sell_price_used)
            sell_filled = True
            if not self.dry_run:
                self.store.set_state(
                    current_symbol=None,
                    current_units=Decimal("0"),
                    frozen=False,
                    freeze_reason=None,
                    details={
                        "awaiting_buy": {
                            "target_symbol": target_symbol,
                            "source_symbol": source_symbol,
                            "signal_id": signal_id,
                            "order_id": order_id,
                            "sell_notional": str(sell_notional),
                            "sell_qty": units,
                            "sell_price": sell_price_used,
                            "sell_label": sell_label,
                            "reason": "SELL_FILLED_BUYING",
                        }
                    },
                )

            ok, filled_qty, buy_label, buy_notif, buy_price, _power = self._buy_with_retries(
                symbol=target_symbol,
                base_price=buy_base,
                sell_notional=sell_notional,
                order_id=order_id,
                sell_label=sell_label,
            )
            if not ok:
                self._mark_awaiting_buy(
                    order_id=order_id,
                    source_symbol=source_symbol,
                    target_symbol=target_symbol,
                    signal_id=signal_id,
                    sell_notional=sell_notional,
                    sell_qty=units,
                    sell_price=sell_price_used,
                    sell_label=sell_label,
                    reason="SELL_OK_BUY_RETRY_PENDING",
                    broker_notification=buy_notif,
                )
                self.client.save_debug(f"buy_retry_{signal_id}")
                notify_ops(
                    f"Live A فروش {source_symbol} پر شد؛ خرید {target_symbol} هنوز کامل نیست. "
                    f"فریز نمی‌شود — تیک بعدی دوباره قیمت را جابه‌جا می‌کند.\n{buy_notif}"
                )
                return

            if not self.dry_run:
                self.store.set_state(
                    current_symbol=target_symbol,
                    current_units=filled_qty,
                    last_signal_id=signal_id,
                    frozen=False,
                    freeze_reason=None,
                    details={
                        "cost_rial": int(filled_qty * Decimal(buy_price)),
                        "entry_price": int(buy_price),
                    },
                )
            self.store.update_order(
                order_id,
                status="DRY_RUN" if self.dry_run else "FILLED",
                price=Decimal(buy_price),
                quantity=filled_qty,
                broker_notification=buy_notif,
                error_message=None,
                details={
                    "sell_qty": units,
                    "sell_price": sell_price_used,
                    "buy_qty": int(filled_qty),
                    "buy_price": buy_price,
                    "sell_button": sell_label,
                    "buy_button": buy_label,
                },
            )
            mode = "DRY-RUN " if self.dry_run else "حساب واقعی | "
            notify_ops(
                f"⚡️ {mode}Rotation Strategy A\n"
                f"{source_symbol} → {target_symbol}\n"
                f"فروش {units} @ {sell_price_used:,} ریال | "
                f"خرید {int(filled_qty)} @ {buy_price:,} ریال"
            )
        except Exception as exc:
            logger.exception("rotation failed signal=%s", signal_id)
            self.client.save_debug(f"rotate_error_{signal_id}")
            if sell_filled and source_symbol and target_symbol:
                self._mark_awaiting_buy(
                    order_id=order_id,
                    source_symbol=source_symbol,
                    target_symbol=target_symbol,
                    signal_id=signal_id,
                    sell_notional=sell_notional or (Decimal(units) * Decimal(sell_price_used or 0)),
                    sell_qty=units,
                    sell_price=sell_price_used,
                    sell_label=sell_label,
                    reason=f"SELL_OK_EXCEPTION:{exc}",
                )
                notify_ops(
                    f"Live A بعد از فروش {source_symbol} خطا خورد؛ فریز نیست — "
                    f"خرید {target_symbol} را دوباره امتحان می‌کنم.\n{exc}"
                )
            else:
                self.store.update_order(order_id, status="FAILED", error_message=str(exc))


def main() -> int:
    _configure_logging()
    lock = _LiveProcessLock(LIVE_LOCK_PATH)
    lock.acquire()
    worker = LiveStrategyAWorker()
    signal.signal(signal.SIGTERM, worker.request_stop)
    signal.signal(signal.SIGINT, worker.request_stop)
    try:
        worker.run_forever()
    finally:
        lock.release()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
