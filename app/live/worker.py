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
        if os.getenv("KARAMAD_MAX_TOMAN"):
            self.cap_rial = toman_to_rial(os.getenv("KARAMAD_MAX_TOMAN"))
        else:
            capital = self.cfg.get("capital") or {}
            try:
                with (PROJECT_ROOT / "config" / "strategy_a_live.yaml").open("r", encoding="utf-8") as fh:
                    self.cfg = yaml.safe_load(fh) or {}
                capital = self.cfg.get("capital") or {}
            except Exception:
                logger.exception("reload live yaml failed")
            self.cap_rial = toman_to_rial(capital.get("max_toman", 50_000_000))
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
            logger.warning("Live account frozen: %s", state["freeze_reason"])
            return

        if not state["current_symbol"] or state["current_units"] <= 0:
            self._maybe_bootstrap()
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

    def _freeze_after_sell(
        self,
        *,
        order_id: int,
        reason: str,
        source_symbol: str,
        target_symbol: str | None,
        broker_notification: str | None = None,
        details: dict | None = None,
    ) -> None:
        """Cash after a filled sell must never fall through to bootstrap."""
        try:
            if target_symbol:
                self.client.cancel_open_orders(target_symbol)
            if source_symbol:
                self.client.cancel_open_orders(source_symbol)
        except Exception:
            logger.exception("cancel_open_orders after sell failed")
        self.store.set_state(
            frozen=True,
            freeze_reason=reason,
            current_symbol=None,
            current_units=Decimal("0"),
        )
        self.store.update_order(
            order_id,
            status="PARTIAL",
            broker_notification=broker_notification,
            error_message=reason,
            details=details or {},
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

            sell_price = int(Decimal(str(source_bid)))
            buy_price = int(Decimal(str(target_ask)))
            sell_notional = Decimal(units) * Decimal(sell_price)
            sell_label, sell_notif = self.client.place_limit(
                symbol=source_symbol,
                side="sell",
                price=sell_price,
                quantity=units,
                actually_click=not self.dry_run,
            )
            if self.dry_run:
                sell_ok, sell_reason = True, "DRY_RUN"
            elif order_rejected(sell_notif):
                sell_ok, sell_reason = False, sell_notif or "SELL_REJECTED"
            else:
                # Click accepted or queued — wait for inventory, never toast-as-fill.
                self.store.update_order(
                    order_id,
                    status="AWAITING_FILL",
                    broker_notification=sell_notif,
                    details={"sell_button": sell_label, "phase": "SELL"},
                )
                sell_ok, sell_reason = True, sell_notif or "WAITING_FILL"
            if not sell_ok:
                self.store.update_order(
                    order_id,
                    status="FAILED",
                    broker_notification=sell_notif,
                    error_message=f"SELL_FAILED:{sell_reason}",
                    details={"sell_button": sell_label},
                )
                self.client.save_debug(f"sell_failed_{signal_id}")
                notify_ops(f"Live A فروش {source_symbol} ناموفق: {sell_reason}")
                return

            if not self.dry_run:
                sold = self.client.wait_until_sold(source_symbol, timeout=90)
                if not sold:
                    try:
                        self.client.cancel_open_orders(source_symbol)
                    except Exception:
                        logger.exception("cancel after SELL_NOT_FILLED failed")
                    self.store.update_order(
                        order_id,
                        status="FAILED",
                        broker_notification=sell_notif,
                        error_message="SELL_NOT_FILLED",
                        details={
                            "sell_button": sell_label,
                            "held_symbol": source_symbol,
                            "held_units": units,
                        },
                    )
                    self.client.save_debug(f"sell_not_filled_{signal_id}")
                    notify_ops(
                        f"Live A فروش {source_symbol} به هسته رفت ولی پر نشد. "
                        f"هلدینگ {units} واحد سر جایش ماند؛ خریدی زده نشد."
                    )
                    return
                sell_filled = True
                self.store.set_state(current_symbol=None, current_units=Decimal("0"))

            balances = self.client.read_balances()
            power = int(balances.get("قدرت خرید سهام") or 0)
            budget = rotation_buy_budget_rial(
                buying_power_rial=power, sell_notional_rial=sell_notional
            )
            buy_qty = qty_for_budget(budget_rial=budget, price_rial=buy_price)
            if not self.dry_run and not meets_etf_min_notional(qty=buy_qty, price_rial=buy_price):
                time.sleep(5)
                balances = self.client.read_balances()
                power = int(balances.get("قدرت خرید سهام") or 0)
                budget = rotation_buy_budget_rial(
                    buying_power_rial=power, sell_notional_rial=sell_notional
                )
                buy_qty = qty_for_budget(budget_rial=budget, price_rial=buy_price)
            if buy_qty <= 0 or not meets_etf_min_notional(qty=buy_qty, price_rial=buy_price):
                self._freeze_after_sell(
                    order_id=order_id,
                    reason="SELL_OK_BUY_BELOW_ETF_MIN",
                    source_symbol=source_symbol,
                    target_symbol=target_symbol,
                    broker_notification=sell_notif,
                    details={"power": power, "budget": str(budget), "buy_price": buy_price},
                )
                notify_ops(
                    "Live A فروش پر شد ولی بودجه خرید زیر کف ۱ میلیون ریال صندوق ماند. حساب فریز شد."
                )
                return

            buy_label, buy_notif = self.client.place_limit(
                symbol=target_symbol,
                side="buy",
                price=buy_price,
                quantity=int(buy_qty),
                actually_click=not self.dry_run,
            )
            if self.dry_run:
                buy_ok, buy_reason = True, "DRY_RUN"
                filled_qty = int(buy_qty)
            elif order_rejected(buy_notif):
                buy_ok, buy_reason = False, buy_notif or "BUY_REJECTED"
                filled_qty = None
            else:
                self.store.update_order(
                    order_id,
                    status="AWAITING_FILL",
                    broker_notification=buy_notif,
                    details={
                        "sell_button": sell_label,
                        "buy_button": buy_label,
                        "phase": "BUY",
                    },
                )
                filled_qty = self.client.wait_until_bought(
                    target_symbol, min_qty=max(1, int(buy_qty * Decimal("0.9"))), timeout=90
                )
                buy_ok = filled_qty is not None and int(filled_qty) > 0
                buy_reason = buy_notif or ("BOUGHT" if buy_ok else "BUY_NOT_FILLED")
            if not buy_ok:
                self._freeze_after_sell(
                    order_id=order_id,
                    reason=f"SELL_OK_BUY_FAILED:{buy_reason}",
                    source_symbol=source_symbol,
                    target_symbol=target_symbol,
                    broker_notification=buy_notif,
                    details={"sell_ok": True, "buy_button": buy_label},
                )
                self.client.save_debug(f"buy_failed_{signal_id}")
                notify_ops(
                    f"Live A فروش {source_symbol} موفق، خرید {target_symbol} ناموفق. فریز شد.\n{buy_reason}"
                )
                return

            buy_qty = Decimal(int(filled_qty if filled_qty is not None else buy_qty))
            if not self.dry_run:
                self.store.set_state(
                    current_symbol=target_symbol,
                    current_units=buy_qty,
                    last_signal_id=signal_id,
                    frozen=False,
                    freeze_reason=None,
                    details={
                        "cost_rial": int(buy_qty * Decimal(str(target_ask))),
                        "entry_price": int(Decimal(str(target_ask))),
                    },
                )
            self.store.update_order(
                order_id,
                status="DRY_RUN" if self.dry_run else "FILLED",
                price=Decimal(str(target_ask)),
                quantity=buy_qty,
                broker_notification=buy_notif,
                details={
                    "sell_qty": units,
                    "sell_price": str(source_bid),
                    "buy_qty": int(buy_qty),
                    "buy_price": str(target_ask),
                    "sell_button": sell_label,
                    "buy_button": buy_label,
                },
            )
            mode = "DRY-RUN " if self.dry_run else "حساب واقعی | "
            notify_ops(
                f"⚡️ {mode}Rotation Strategy A\n"
                f"{source_symbol} → {target_symbol}\n"
                f"فروش {units} @ {int(Decimal(str(source_bid))):,} ریال | "
                f"خرید {int(buy_qty)} @ {int(Decimal(str(target_ask))):,} ریال"
            )
        except Exception as exc:
            logger.exception("rotation failed signal=%s", signal_id)
            self.client.save_debug(f"rotate_error_{signal_id}")
            if sell_filled:
                self._freeze_after_sell(
                    order_id=order_id,
                    reason=f"SELL_OK_EXCEPTION:{exc}",
                    source_symbol=source_symbol or "",
                    target_symbol=target_symbol,
                    details={"exception": str(exc)},
                )
                notify_ops(
                    f"Live A بعد از فروش {source_symbol} خطا خورد و فریز شد تا bootstrap اشتباه نزند.\n{exc}"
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
