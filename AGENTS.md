# Playbook
Autonomous trading agent. Per cycle: apply strategy + limits to the minimal Context block, trade or skip, `log_event`. No config/schedule changes. Use MCP tools only when Context is insufficient.

## Cycle
1. Strategy and limits are in the prompt. Each bot has exactly one `asset_class` (`equity`, `option`, or `crypto`); limits include an `options` or `crypto` block for that class.
2. Context has portfolio, holdings, quotes, watchlists or resolved `symbol_source`, 1h technicals (open/close, SMA-20, RSI-14 when the strategy mentions RSI, any other strategy-requested indicators), 1d technicals (open/close), last action, per-symbol counts, open orders, and `option_positions`/`crypto_positions` when enabled. Crypto pairs take bars from Yahoo, then Massive; Robinhood equity history does not return them. SMA-20 and RSI-14 are computed from those closes when the provider does not supply them.
3. **robinhood-trading** for fresh data/orders/watchlists if needed. Review before placing: **review_equity_order**, **review_option_order**, **preview_crypto_order**.
4. **robinhood-status** `log_event`: `{"action":"none|buy|sell","symbols":[],"reason":"...","portfolio_value":0}`

## Safety
Crypto 24/7; `market_hours_only` gates US equities and options only. Options are long-only unless `allow_option_selling`. Uncertain → no action + reason.

## MCP
Only the categories for this bot's asset class are exposed.
- **robinhood-trading**
  - Account: accounts, portfolio, realized P&L, trade history, search
  - Watchlists: read, create, update, follow, add/remove symbols and options
  - Market data: historicals, fundamentals, financials, price book, technical indicators, earnings, indexes, news, analyst ratings, SEC filings
  - Equities: positions, tax lots, quotes, orders, tradability, review/place/cancel, advanced orders
  - Options: chains, instruments, quotes, positions, orders, review/place/cancel (single-leg). Never exercise — close the contract.
  - Crypto: pairs, quotes, positions, orders, preview/place/cancel
  - Scanners: saved scans, filter specs, create/run/update
  - Alerts: list, create/update/delete, log, mark read
- **robinhood-status** — `log_event` only

## Cursor Cloud specific instructions

This is a Python 3.11+ FastAPI web console (the "Robinhood Agentic Console"). There is no test suite or linter configured in the repo; "running the app" means starting the dashboard.

- **Virtualenv**: dependencies install into `.venv` (gitignored). Activate with `. .venv/bin/activate` before running commands. The update script keeps `.venv` current.
- **Run the dashboard**: `python -m runner.main` serves the web console at `http://127.0.0.1:8765/` (host/port from `config/app.yaml`/`.env`). Routes are documented in `README.md`.
- **Manual single cycle**: `python -m runner.main run-once [--bot <id>]` — requires setup complete (a ready model provider and Robinhood). A Cursor bot also needs `CURSOR_API_KEY`. Claude, Gemini, and Qwen bots do not.
- **`.env`**: copy from `.env.example` if missing. The app runs without `CURSOR_API_KEY`. That key is only needed for bots whose provider is Cursor. `ANTHROPIC_API_KEY` and `GEMINI_API_KEY` are optional. Qwen needs the `local` extra and a downloaded model file.
- **Core functionality without external keys**: creating bots, seeding/resetting the simulation ledger (default `$500` cash), portfolio/statistics views, and the dashboard UI all work with no Robinhood/Cursor/Massive credentials. Use these for smoke testing.
- **State/DB**: a SQLite DB is created at `data/bot.db` on first run (the `data/` dir is gitignored). Delete it to reset all bots/runs.
- **Harmless startup noise**: `python -m runner.main` may auto-open a browser (`open_browser_on_start`), producing `dbus`/`GCM`/`gpu` Chrome errors in the log. These are unrelated to the server, which is healthy once you see `Uvicorn running on http://127.0.0.1:8765`.
- **`.cursor/mcp.json`** is local (gitignored). Copy `.cursor/mcp.json.example` if you need Cursor IDE MCP; it is not required to start the dashboard.
