#!/usr/bin/env python3
"""Bot-Hosting entry point for the read-only strategy dashboard."""
import os
import uvicorn

if __name__ == "__main__":
    port = int(os.environ.get("SERVER_PORT", os.environ.get("PORT", "8000")))
    uvicorn.run("dashboard.app:app", host="0.0.0.0", port=port, proxy_headers=True)
