"""Test each step of the smart paste pipeline."""

from dotenv import load_dotenv
load_dotenv()

import sys

print("=" * 50)
print("  Testing Smart Paste Pipeline")
print("=" * 50)

# 1. Test screenshot
print("\n[1/4] Taking screenshot...")
try:
    from smart_paste import take_screenshot_b64
    b64 = take_screenshot_b64()
    print(f"  OK — screenshot captured ({len(b64)} bytes base64)")
except Exception as e:
    print(f"  FAIL — {e}")
    sys.exit(1)

# 2. Test clipboard history
print("\n[2/4] Grabbing clipboard history...")
try:
    from smart_paste import get_clipboard_history
    items = get_clipboard_history()
    print(f"  OK — found {len(items)} item(s):")
    for i, item in enumerate(items):
        preview = item[:80].replace("\n", "\\n")
        print(f"    {i+1}. {preview}")
except Exception as e:
    print(f"  FAIL — {e}")
    sys.exit(1)

# 3. Test GPT call (only if we have 2+ items)
if len(items) >= 2:
    print(f"\n[3/4] Asking GPT which item is most relevant to screen...")
    try:
        from smart_paste import pick_best_item
        best = pick_best_item(b64, items)
        print(f"  OK — GPT picked item #{best+1}")
    except Exception as e:
        print(f"  FAIL — {e}")
        sys.exit(1)
else:
    print(f"\n[3/4] Skipping GPT call (need 2+ clipboard items, got {len(items)})")
    print("  Copy a few different things to clipboard first!")

# 4. Test hotkey registration
print("\n[4/4] Testing hotkey registration...")
try:
    import keyboard
    keyboard.add_hotkey("ctrl+alt+v", lambda: None)
    keyboard.remove_all_hotkeys()
    print("  OK — keyboard hotkey registration works")
except Exception as e:
    print(f"  FAIL — {e}")
    sys.exit(1)

print("\n" + "=" * 50)
print("  All tests passed!")
print("=" * 50)
