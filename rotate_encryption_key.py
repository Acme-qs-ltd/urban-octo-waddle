"""
Re-encrypt the shipping columns in the Orders tab with a new SHEET_ENCRYPTION_KEY.

Use this when the encryption key has to change (for example because it was
exposed). Without it, changing the key makes every stored shipping name and
address unreadable.

Steps:
  1. Stop the bot.
  2. In .env, rename the current key line to SHEET_ENCRYPTION_KEY_OLD and add
     a freshly generated SHEET_ENCRYPTION_KEY.
  3. python rotate_encryption_key.py          (dry run: reports, writes nothing)
  4. python rotate_encryption_key.py apply    (writes the re-encrypted values)
  5. Check /shipto on an old order, then delete SHEET_ENCRYPTION_KEY_OLD from .env.
  6. Start the bot.

Safe to run twice: values already under the new key are simply re-encrypted.
Values that neither key can read (e.g. legacy plain text) are left untouched.
"""

import os
import sys

import gspread.utils
from cryptography.fernet import Fernet, InvalidToken, MultiFernet

import config
import sheets

ENCRYPTED_COLUMNS = ("shipping_name", "shipping_address")


def rotate_column(values: list[str], multi: MultiFernet):
    """Return (new_values, rotated_count, unreadable_count)."""
    new_values, rotated, unreadable = [], 0, 0
    for value in values:
        if not value:
            new_values.append(value)
            continue
        try:
            new_values.append(multi.rotate(value.encode()).decode())
            rotated += 1
        except InvalidToken:
            new_values.append(value)
            unreadable += 1
    return new_values, rotated, unreadable


def main(argv: list[str]) -> int:
    args = argv[1:]
    if args not in ([], ["apply"]):
        print("Usage: python rotate_encryption_key.py [apply]")
        return 2
    apply = args == ["apply"]

    old_key = os.getenv("SHEET_ENCRYPTION_KEY_OLD")
    new_key = config.SHEET_ENCRYPTION_KEY
    if not old_key or not new_key:
        print("Set both SHEET_ENCRYPTION_KEY (new) and SHEET_ENCRYPTION_KEY_OLD (old) in .env.")
        return 2
    if old_key == new_key:
        print("SHEET_ENCRYPTION_KEY and SHEET_ENCRYPTION_KEY_OLD are the same. Generate a new key first.")
        return 2

    multi = MultiFernet([Fernet(new_key.encode()), Fernet(old_key.encode())])

    ws = sheets._orders_ws()
    rows = ws.get_all_values()
    if len(rows) < 2:
        print("Orders tab has no orders. Nothing to do.")
        return 0
    header, data = rows[0], rows[1:]

    updates = []
    total_unreadable = 0
    for name in ENCRYPTED_COLUMNS:
        if name not in header:
            print(f"Orders tab has no '{name}' column. Stopping without changes.")
            return 1
        col = header.index(name)
        current = [row[col] if col < len(row) else "" for row in data]
        new_values, rotated, unreadable = rotate_column(current, multi)
        total_unreadable += unreadable
        print(f"{name}: {rotated} to re-encrypt, {unreadable} unreadable (left as is)")
        start = gspread.utils.rowcol_to_a1(2, col + 1)
        end = gspread.utils.rowcol_to_a1(len(data) + 1, col + 1)
        updates.append({"range": f"{start}:{end}", "values": [[v] for v in new_values]})

    if total_unreadable:
        print("Unreadable values were encrypted with neither key, or were never encrypted.")

    if not apply:
        print("Dry run only. Run again with 'apply' to write the changes.")
        return 0

    ws.batch_update(updates, value_input_option="RAW")
    print("Done. Check /shipto on an old order, then remove SHEET_ENCRYPTION_KEY_OLD from .env.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
