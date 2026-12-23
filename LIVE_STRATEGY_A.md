# Live Strategy A (Karamad) — parallel to paper

Paper Strategy A/B keep running in `wallex-gold.service`. This worker is a
**separate** Linux Chrome session on Karamad and only consumes Strategy A
signals (`RELATIVE_BUY_HOLD`).

## Money

- Cap on **new** cash: set in `config/strategy_a_live.yaml` (`capital.max_toman`,
  currently **5,000,000** toman) or override with `KARAMAD_MAX_TOMAN`
- Budget = `min(قدرت خرید سهام, cap)`
- Rotations invest the live position, including profit
- Symbols: the 10 gold funds. Afran / Strategy B are never sent

## Safety (live fills)

- Bootstrap and rotation **never** treat “queued to core” toasts as fills
- After a real sell fill the worker **does not freeze**. It cancels resting
  tickets and nudges limit prices toward the band edge (`fill_attempts` /
  `fill_nudge_steps` in `strategy_a_live.yaml`) until the buy fills and the
  rotation completes. Mid-rotation cash is tracked as `details.awaiting_buy`
  so bootstrap cannot spend it on عیار by mistake; the next tick resumes the buy
- An approved catch-up rotation can be stored as `details.pending_manual_rotation`
  and runs on the next open session if the live holding still matches the source
- Worker and `manual_live_rotate.py` share `runtime_state/karamad_live.lock`
- `frozen` remains only for an explicit ops freeze, not automatic post-sell lock

## Enable on the VPS

1. Keep `wallex-gold.service` running.
2. Put broker credentials in `.env` (gitignored):

```
KARAMAD_LIVE_ENABLED=true
KARAMAD_DRY_RUN=true
KARAMAD_USERNAME=...
KARAMAD_PASSWORD=...
KARAMAD_MAX_TOMAN=5000000
```

3. `sudo bash scripts/install_live_a.sh`
4. `sudo systemctl start karamad-live-a`

With `KARAMAD_DRY_RUN=true` the worker logs in, fills the form, and **does not
click**. Set `false` only after a dry-run login looks right.

Kill switch: create `runtime_state/LIVE_A_KILL` to skip all live orders without
touching paper.

## Tables

`live_orders` and `live_account_state` — not `transactions` / `positions_current`.
If a sell fills and the buy is still open, state stays `awaiting_buy` (not frozen)
and Bale is notified while retries continue.

## ChromeDriver on Iranian VPS

Karamad live uses system Chrome plus `/usr/local/bin/chromedriver`. Selenium Manager
cannot download Chrome for Testing from `storage.googleapis.com` from this host
(HTTP 403). If Chrome updates, copy a matching chromedriver:

```bash
# from a machine that can reach Google storage:
# https://storage.googleapis.com/chrome-for-testing-public/<chrome-version>/linux64/chromedriver-linux64.zip
scp -P 2222 chromedriver root@HOST:/usr/local/bin/chromedriver
```

Set `CHROMEDRIVER=/usr/local/bin/chromedriver` in `.env`.

## Sahra WAF / Chrome fingerprint

`karamad.ephoenix.ir` returns Access Denied for HeadlessChrome and Chrome 152
user-agents from the GoldFund VPS. The live client spoofs a Chrome 124 Windows
UA and clears `navigator.webdriver`. Keep `KARAMAD_HEADLESS=false` and run under
Xvfb (`karamad-live-a.service` already does this).
