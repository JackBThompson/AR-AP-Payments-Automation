"""
scripts/setup_vendors.py
=============================================================================
WHAT THIS FILE IS
    One-time setup script. QuickBooks vendors have no bank details, so this
    reads data/vendor_bank_accounts.json and creates a Modern Treasury
    counterparty (with a sandbox bank account) for every synced vendor that
    doesn't have one yet. Two vendors get the return-test account numbers so
    the demo can show an R02 / R03 return end to end.

    First-time setup does NOT start the fraud hold (bank_changed_at stays
    empty). Only a later CHANGE via PUT /vendors/{id}/bank-account does.

HOW TO TEST IT YOURSELF
    1. Sync vendors first:   curl -X POST localhost:8000/sync/quickbooks
    2. Preview, no API calls: python scripts/setup_vendors.py --dry-run
    3. Create for real:       python scripts/setup_vendors.py
    4. Check:                 curl localhost:8000/vendors   (account_last4 filled in)
    Running it twice is safe: vendors that already have an account are skipped.
=============================================================================
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# Make `import app` work when the script is run from any folder.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from app import db, mt_out  # noqa: E402

BANK_FILE = PROJECT_ROOT / "data" / "vendor_bank_accounts.json"


# -----------------------------------------------------------------------------
# Pick the bank details for one vendor: an exact name match, else the default.
# -----------------------------------------------------------------------------
def details_for(name: str, config: dict) -> dict:
    return config.get("vendors", {}).get(name, config["default"])


# -----------------------------------------------------------------------------
# Main loop: one Modern Treasury counterparty per vendor without an account.
# Account numbers are printed masked, never in full.
# -----------------------------------------------------------------------------
def main() -> int:
    parser = argparse.ArgumentParser(
        description="Create Modern Treasury sandbox bank accounts for synced vendors.")
    parser.add_argument("--dry-run", action="store_true", help="show the plan, call nothing")
    args = parser.parse_args()

    db.init_db()
    bank_config = json.loads(BANK_FILE.read_text())
    vendors = db.list_vendors()
    if not vendors:
        print("No vendors found. Run POST /sync/quickbooks first.")
        return 1

    created = skipped = failed = 0
    for vendor in vendors:
        if vendor["mt_account_id"]:
            print(f"  skip   {vendor['name']:<35} already has ****{vendor['account_last4']}")
            skipped += 1
            continue

        d = details_for(vendor["name"], bank_config)
        label = f"****{d['account_number'][-4:]} ({d.get('note', '')})"
        if args.dry_run:
            print(f"  would  {vendor['name']:<35} -> {label}")
            continue

        try:
            mt_out.set_vendor_bank_account(vendor["id"], d["routing_number"],
                                           d["account_number"], d.get("account_type", "checking"))
            print(f"  create {vendor['name']:<35} -> {label}")
            created += 1
        except Exception as exc:  # report and keep going for the remaining vendors
            print(f"  FAIL   {vendor['name']:<35} {exc}")
            failed += 1

    print(f"\nDone: {created} created, {skipped} skipped, {failed} failed"
          + (" (dry run, nothing called)" if args.dry_run else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
