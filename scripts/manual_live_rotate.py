#!/usr/bin/env python3
"""One-shot Live A rotate on Karamad. Stop karamad-live-a first. Does not touch paper."""

from __future__ import annotations

import argparse
import fcntl
import logging
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

import yaml
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
load_dotenv(PROJECT_ROOT / ".env")

from app.database import SessionLocal  # noqa: E402
from app.live.fill import nudge_limit_price  # noqa: E402
from app.live.karamad_client import KaramadClient  # noqa: E402
from app.live.notify import notify_ops  # noqa: E402
from app.live.policy import order_rejected  # noqa: E402
from app.live.sizing import (  # noqa: E402
    meets_etf_min_notional,
    qty_for_budget,
    rotation_buy_budget_rial,
    toman_to_rial,
)
from app.live.store import LiveStore  # noqa: E402

LIVE_LOCK_PATH = PROJECT_ROOT / "runtime_state" / "karamad_live.lock"
FILL_ATTEMPTS = 5
FILL_WAIT_SECONDS = 45
FILL_NUDGE_STEPS = 4

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("wallex_gold.live.manual")


def _client() -> KaramadClient:
    with (PROJECT_ROOT / "config" / "strategy_a_live.yaml").open("r", encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
    broker = cfg.get("broker") or {}
    execution = cfg.get("execution") or {}
    return KaramadClient(
        username=os.getenv("KARAMAD_USERNAME", "").strip(),
        password=os.getenv("KARAMAD_PASSWORD", "").strip(),
        login_url=broker.get("login_url", "https://karamad.ephoenix.ir/auth/login"),
        dashboard_url=broker.get(
            "dashboard_url", "https://karamad.ephoenix.ir/dashboard/premium/stock"
        ),
        artifact_dir=PROJECT_ROOT / "logs" / "live",
        user_data_dir=PROJECT_ROOT / "runtime_state" / "chrome-profile",
        confirm_seconds=float(execution.get("confirm_seconds", 2)),
        headless=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", default="گوهر")
    parser.add_argument("--target", default="گنج")
    parser.add_argument("--qty", type=int, default=0, help="0 = read sellable from Karamad")
    parser.add_argument("--buy-only", action="store_true")
    parser.add_argument("--budget-rial", type=int, default=0, help="with --buy-only, size the ticket from this sleeve remainder")
    args = parser.parse_args()

    LIVE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = LIVE_LOCK_PATH.open("w", encoding="utf-8")
    try:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        logger.error("karamad_live.lock held — stop karamad-live-a first")
        return 3
    lock_fh.write(str(os.getpid()))
    lock_fh.flush()

    store = LiveStore(SessionLocal)
    client = _client()
    if args.buy_only:
        intent = f"MANUAL_TOPUP:{datetime.now(timezone.utc).date().isoformat()}"
    else:
        intent = f"MANUAL_SYNC:{datetime.now(timezone.utc).date().isoformat()}"
    order_id = store.claim_intent(
        intent,
        action="MANUAL_SYNC",
        source_symbol=None if args.buy_only else args.source,
        target_symbol=args.target,
        dry_run=False,
    )
    if order_id is None:
        logger.error("intent already filled: %s", intent)
        return 2
    try:
        client.ensure_dashboard()
        quotes = store.latest_active_quotes()
        source_bid = int(Decimal(str((quotes.get(args.source) or {}).get("best_bid") or 0)))
        target_ask = int(Decimal(str((quotes.get(args.target) or {}).get("best_ask") or 0)))
        if target_ask <= 0:
            raise RuntimeError(f"QUOTE_MISSING ask={target_ask}")
        if args.buy_only:
            client.select_symbol(args.target)
            have = int(client.read_sellable_qty() or 0)
            extra = args.qty
            budget_rial = args.budget_rial
            if extra <= 0 and budget_rial <= 0:
                balances = client.read_balances()
                power = int(balances.get("قدرت خرید سهام") or 0)
                budget_rial = int(power * 0.998)
                logger.info("auto-read broker buying power=%s -> budget_rial=%s", power, budget_rial)
            if extra <= 0 and budget_rial > 0:
                extra = int(qty_for_budget(budget_rial=budget_rial, price_rial=target_ask))
            if extra <= 0:
                raise RuntimeError("NO_BUY_QTY")
            if not meets_etf_min_notional(qty=extra, price_rial=target_ask):
                raise RuntimeError(f"BUY_BELOW_ETF_MIN extra={extra} ask={target_ask}")
            logger.info("top-up buy %s have=%s extra=%s @ %s", args.target, have, extra, target_ask)
            buy_label, buy_notif = client.place_limit(
                symbol=args.target,
                side="buy",
                price=target_ask,
                quantity=int(extra),
                actually_click=True,
            )
            if order_rejected(buy_notif):
                raise RuntimeError(f"BUY_REJECTED:{buy_notif}")
            filled = client.wait_until_bought(
                args.target, min_qty=max(have + 1, int((have + extra) * 0.8)), timeout=120
            )
            if not filled:
                raise RuntimeError(f"BUY_NOT_FILLED:{buy_notif}")
            store.set_state(
                current_symbol=args.target,
                current_units=Decimal(int(filled)),
                frozen=False,
                freeze_reason=None,
                details={
                    "cost_rial": int(Decimal(int(filled)) * Decimal(target_ask)),
                    "entry_price": int(target_ask),
                    "manual_topup": True,
                },
            )
            store.update_order(
                order_id,
                status="FILLED",
                price=Decimal(target_ask),
                quantity=Decimal(int(filled)),
                broker_notification=buy_notif,
                details={
                    "kind": "manual_topup",
                    "had": have,
                    "extra": extra,
                    "buy_button": buy_label,
                },
            )
            logger.info("top-up done %s now x%s", args.target, filled)
            return 0
        if source_bid <= 0:
            raise RuntimeError(f"QUOTE_MISSING bid={source_bid}")

        import time

        client.select_symbol(args.source)
        qty = args.qty or int(client.read_sellable_qty() or 0)
        if qty <= 0:
            raise RuntimeError("NO_SELLABLE_QTY")
        sell_base = int(source_bid)
        sell_label = None
        sell_notif = None
        sell_price = sell_base
        sold = False
        for attempt in range(FILL_ATTEMPTS):
            high, low = client.read_threshold_prices()
            sell_price = nudge_limit_price(
                side="sell",
                base=sell_base,
                low=int(low),
                high=int(high),
                attempt=attempt,
                steps=FILL_NUDGE_STEPS,
            )
            logger.info("manual sell attempt %s @ %s", attempt + 1, sell_price)
            sell_label, sell_notif = client.place_limit(
                symbol=args.source,
                side="sell",
                price=sell_price,
                quantity=qty,
                actually_click=True,
            )
            if order_rejected(sell_notif):
                try:
                    client.cancel_open_orders(args.source)
                except Exception:
                    logger.exception("manual cancel after sell reject")
                continue
            if client.wait_until_sold(args.source, timeout=FILL_WAIT_SECONDS):
                sold = True
                break
            try:
                client.cancel_open_orders(args.source)
            except Exception:
                logger.exception("manual cancel after sell miss")
            time.sleep(1.5)
        if not sold:
            raise RuntimeError(f"SELL_NOT_FILLED_AFTER_RETRIES:{sell_notif}")

        sell_notional = Decimal(qty) * Decimal(sell_price)
        buy_label = None
        buy_notif = None
        buy_price = int(target_ask)
        filled = None
        power = 0
        for attempt in range(FILL_ATTEMPTS):
            balances = client.read_balances()
            power = int(balances.get("قدرت خرید سهام") or 0)
            if power <= 0 and attempt == 0:
                time.sleep(8)
                balances = client.read_balances()
                power = int(balances.get("قدرت خرید سهام") or 0)
            client.select_symbol(args.target)
            high, low = client.read_threshold_prices()
            buy_price = nudge_limit_price(
                side="buy",
                base=int(target_ask),
                low=int(low),
                high=int(high),
                attempt=attempt,
                steps=FILL_NUDGE_STEPS,
            )
            budget = rotation_buy_budget_rial(
                buying_power_rial=power, sell_notional_rial=sell_notional
            )
            buy_qty = qty_for_budget(budget_rial=budget, price_rial=buy_price)
            if not meets_etf_min_notional(qty=buy_qty, price_rial=buy_price):
                logger.info("manual buy wait power=%s budget=%s", power, budget)
                time.sleep(3)
                continue
            logger.info("manual buy attempt %s %s x%s @ %s", attempt + 1, args.target, int(buy_qty), buy_price)
            buy_label, buy_notif = client.place_limit(
                symbol=args.target,
                side="buy",
                price=buy_price,
                quantity=int(buy_qty),
                actually_click=True,
            )
            if order_rejected(buy_notif):
                try:
                    client.cancel_open_orders(args.target)
                except Exception:
                    logger.exception("manual cancel after buy reject")
                continue
            filled = client.wait_until_bought(
                args.target, min_qty=max(1, int(buy_qty * Decimal("0.9"))), timeout=FILL_WAIT_SECONDS
            )
            if filled is not None and int(filled) > 0:
                break
            try:
                client.cancel_open_orders(args.target)
            except Exception:
                logger.exception("manual cancel after buy miss")
            filled = None
            time.sleep(1.5)
        if filled is None or int(filled) <= 0:
            store.set_state(
                frozen=False,
                freeze_reason=None,
                current_symbol=None,
                current_units=Decimal("0"),
                details={
                    "awaiting_buy": {
                        "target_symbol": args.target,
                        "source_symbol": args.source,
                        "order_id": order_id,
                        "sell_notional": str(sell_notional),
                        "sell_qty": qty,
                        "sell_price": sell_price,
                        "sell_label": sell_label,
                        "reason": "MANUAL_BUY_RETRY_PENDING",
                    }
                },
            )
            raise RuntimeError(f"BUY_NOT_FILLED_AFTER_RETRIES:{buy_notif}")

        store.set_state(
            current_symbol=args.target,
            current_units=Decimal(int(filled)),
            frozen=False,
            freeze_reason=None,
            details={
                "cost_rial": int(Decimal(int(filled)) * Decimal(buy_price)),
                "entry_price": int(buy_price),
                "manual_sync": True,
            },
        )
        store.update_order(
            order_id,
            status="FILLED",
            price=Decimal(buy_price),
            quantity=Decimal(int(filled)),
            broker_notification=buy_notif,
            details={
                "kind": "manual_catchup",
                "sell_qty": qty,
                "sell_price": sell_price,
                "buy_qty": int(filled),
                "buy_price": buy_price,
                "sell_button": sell_label,
                "buy_button": buy_label,
                "power_after_sell": power,
            },
        )
        logger.info("manual sync done %s -> %s x%s", args.source, args.target, filled)
        return 0
    except Exception as exc:
        logger.exception("manual sync failed")
        try:
            client.save_debug("manual_sync_failed")
        except Exception:
            pass
        store.update_order(order_id, status="FAILED", error_message=str(exc))
        notify_ops(f"Live A اصلاح دستی ناموفق: {exc}")
        return 1
    finally:
        client.close()
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
        finally:
            lock_fh.close()


if __name__ == "__main__":
    raise SystemExit(main())
