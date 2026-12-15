"""
mcp_server.py
=============================================================================
WHAT THIS FILE IS
    The AI layer: a READ-ONLY Model Context Protocol (MCP) server. It lets an
    assistant such as Claude Desktop answer finance questions in plain English
    ("Which payments failed or were returned this week, and what should we
    do?") by calling this project's own report endpoints.

WHY IT IS READ-ONLY (a deliberate control, say it in the demo)
    Moving money needs accountable human approval. The assistant can explain
    and recommend; people submit and approve. Concretely:
      * every tool is an HTTP GET to a report endpoint; no tool calls submit,
        approve, send, sync or any other endpoint that changes data
      * each tool is marked read_only_hint=True for the MCP client
      * the API never returns full bank account numbers (only last 4), so they
        can't reach the model

    Built for mcp 2.x, where FastMCP was renamed MCPServer.

HOW TO TEST IT YOURSELF
    1. Start the API:  uvicorn app.main:app --reload   (seeded data is fine)
    2. Quick check without Claude:
         python mcp_server.py --selftest      -> calls each tool and prints results
    3. Interactive inspector (optional):
         mcp dev mcp_server.py
    4. Claude Desktop: add to claude_desktop_config.json, then restart Claude:
         {
           "mcpServers": {
             "ar-ap-payments": {
               "command": "/full/path/to/.venv/bin/python",
               "args": ["/full/path/to/AR-AP-Payments-Automation/mcp_server.py"]
             }
           }
         }
       Ask: "What's our net cash?", "Which payments failed or were returned,
       and what should we do?", "What's the status of BILL-DEMO-3?"
       Then ask it to approve a bill: it should say it can't.
=============================================================================
"""

from __future__ import annotations

import json
import sys

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from app import config

# -----------------------------------------------------------------------------
# Server definition. `instructions` is shown to the model and sets the ground
# rules for how it should use the tools.
# -----------------------------------------------------------------------------
mcp = MCPServer(
    name="ar-ap-payments",
    instructions=(
        "Read-only finance assistant for an AR/AP payments system. Amounts ending in "
        "_cents are integer cents (12500 = $125.00); prefer the formatted dollar fields. "
        "You cannot create, approve or send payments: if asked, explain that a human must "
        "submit (maker) and a different human must approve (checker) via the API."
    ),
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                            idempotent_hint=True, open_world_hint=False)


# -----------------------------------------------------------------------------
# One small, timeout-bounded GET helper. Errors come back as data the model can
# explain ("the API isn't running") instead of crashing the tool call.
# -----------------------------------------------------------------------------
def _get(path: str, params: dict | None = None) -> dict | list:
    try:
        response = httpx.get(f"{config.API_BASE_URL}{path}", params=params, timeout=10)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        return {"error": f"API returned {exc.response.status_code}", "detail": exc.response.text[:300]}
    except httpx.HTTPError as exc:
        return {"error": f"Could not reach the payments API at {config.API_BASE_URL}: {exc}"}


# -----------------------------------------------------------------------------
# Tool 1: open exceptions (both sides) with next steps
# -----------------------------------------------------------------------------
@mcp.tool(annotations=READ_ONLY)
def open_exceptions() -> dict:
    """Failed card payments, disputes, refunds, ACH returns (R02, R03...), held vendors and
    QuickBooks booking failures that are still open, each with a plain-English next step
    and how many days it has been open."""
    return _get("/exceptions")


# -----------------------------------------------------------------------------
# Tool 2: cash summary, optionally for a date window
# -----------------------------------------------------------------------------
@mcp.tool(annotations=READ_ONLY)
def cash_summary(start: str | None = None, end: str | None = None) -> dict:
    """Cash collected from customers, Stripe fees, refunds, cash paid to vendors, payments
    still in flight, and net. Optional start/end dates as YYYY-MM-DD (end is exclusive);
    omit both for all time."""
    return _get("/cash-summary", {k: v for k, v in {"start": start, "end": end}.items() if v})


# -----------------------------------------------------------------------------
# Tool 3: status and history of one bill
# -----------------------------------------------------------------------------
@mcp.tool(annotations=READ_ONLY)
def bill_status(bill_id: str) -> dict:
    """Status of one vendor bill (e.g. BILL-123): who submitted and approved it, every
    payment attempt (ACH or wire, status, return code) and any exceptions."""
    return _get(f"/payments/{bill_id}")


# -----------------------------------------------------------------------------
# Tool 4: anything stuck past its expected settlement window
# -----------------------------------------------------------------------------
@mcp.tool(annotations=READ_ONLY)
def stuck_payments() -> dict:
    """Vendor payments approved several days ago that still haven't settled, and customer
    invoices sent over 30 days ago that are still unpaid."""
    return _get("/reports/stuck")


# -----------------------------------------------------------------------------
# Entry point. --selftest calls every tool once so you can verify the wiring
# without an AI client. Otherwise run over stdio (what Claude Desktop expects).
# -----------------------------------------------------------------------------
if __name__ == "__main__":
    if "--selftest" in sys.argv:
        for name, fn in [("cash_summary", cash_summary), ("open_exceptions", open_exceptions),
                         ("stuck_payments", stuck_payments)]:
            print(f"--- {name} ---")
            print(json.dumps(fn(), indent=2)[:1500])
        sys.exit(0)
    mcp.run()
