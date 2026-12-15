# Trading Strategy Dashboard

A separate, read-only dashboard service. It does not place, modify or cancel orders and does not modify OpenAlgo.

## Deploy
Set Railway root directory to `/dashboard`, start command to:
```sh
uvicorn app:app --host 0.0.0.0 --port $PORT
```
Set `DASHBOARD_API_TOKEN` to a private token and optionally set `DASHBOARD_DATA_DIR` to a mounted persistent volume path such as `/data`.

## Publish a strategy snapshot
POST JSON to `/api/strategies/{strategy_id}` with header `Authorization: Bearer $DASHBOARD_API_TOKEN`.

Example:
```json
{
  "strategy_id": "kite_algo_bot_upstox_paper",
  "strategy_name": "Kite Algo Bot - Upstox Paper",
  "broker": "Upstox",
  "market": "NSE",
  "mode": "paper",
  "status": "running",
  "updated_at": "2026-12-15T10:00:00+05:30",
  "last_scan_at": "2026-12-15T10:00:00+05:30",
  "signals": [{"symbol":"RELIANCE","ltp":1500,"signal":"BUY","reason":"Example reason","timestamp":"2026-12-15T10:00:00+05:30"}],
  "positions": [],
  "trades": [],
  "metrics": {"realized_pnl": 0},
  "errors": []
}
```

The dashboard only displays received values. The example above is documentation only, not seeded data.
