"""
Smart Paste — Context-aware clipboard paste with system tray.

Win+Shift+V to:
1. Screenshot the current screen
2. Grab clipboard history + personal snippets
3. Ask GPT which item is most relevant
4. Auto-paste that item

Run with --tray for system tray mode (no console window).
Run with --install to add to Windows startup.
Run with --uninstall to remove from Windows startup.
"""

from dotenv import load_dotenv
load_dotenv()

import argparse
import base64
import io
import json
import logging
import os
import re
import subprocess
import sys
import time
import threading
from datetime import datetime
from pathlib import Path

import keyboard
import mss
import pyautogui
import pyperclip
from PIL import Image
from openai import OpenAI

# ── Config ──────────────────────────────────────────────────────────────────
HOTKEY = "windows+shift+v"
MODEL = "gpt-4.1-mini"
MAX_CLIPBOARD_ITEMS = 20
APP_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_DIR = os.path.join(APP_DIR, "logs")
SNIPPETS_FILE = os.path.join(APP_DIR, "snippets.json")
STARTUP_NAME = "SmartPaste"
# ────────────────────────────────────────────────────────────────────────────

os.makedirs(LOG_DIR, exist_ok=True)

# ── Logging setup ───────────────────────────────────────────────────────────
logger = logging.getLogger("smart_paste")
logger.setLevel(logging.DEBUG)

# Console handler (only in non-tray mode)
ch = logging.StreamHandler()
ch.setLevel(logging.INFO)
ch.setFormatter(logging.Formatter("[smart_paste] %(message)s"))
logger.addHandler(ch)

# File handler
fh = logging.FileHandler(os.path.join(LOG_DIR, "smart_paste.log"), encoding="utf-8")
fh.setLevel(logging.DEBUG)
fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-5s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
logger.addHandler(fh)

client = OpenAI()
run_counter = 0


# ── Snippets ────────────────────────────────────────────────────────────────

def load_snippets() -> dict[str, str]:
    """Load personal snippets from snippets.json."""
    if not os.path.exists(SNIPPETS_FILE):
        logger.debug("No snippets.json found")
        return {}
    try:
        with open(SNIPPETS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        logger.debug(f"Loaded {len(data)} snippets: {list(data.keys())}")
        return data
    except Exception as e:
        logger.warning(f"Failed to load snippets: {e}")
        return {}


# ── Clipboard history via Windows UWP API ───────────────────────────────────

def get_clipboard_history() -> list[str]:
    DELIM = "<<<--CLIP_SEP-->>>"
    ps_script = r"""
    Add-Type -AssemblyName System.Runtime.WindowsRuntime

    $asTaskGeneric = ([System.WindowsRuntimeSystemExtensions].GetMethods() |
        Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
        $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]

    Function Await($WinRtTask, $ResultType) {
        $asTask = $asTaskGeneric.MakeGenericMethod($ResultType)
        $netTask = $asTask.Invoke($null, @($WinRtTask))
        $netTask.Wait(-1) | Out-Null
        $netTask.Result
    }

    [Windows.ApplicationModel.DataTransfer.Clipboard, Windows.ApplicationModel.DataTransfer, ContentType=WindowsRuntime] | Out-Null
    $result = Await ([Windows.ApplicationModel.DataTransfer.Clipboard]::GetHistoryItemsAsync()) ([Windows.ApplicationModel.DataTransfer.ClipboardHistoryItemsResult])

    $first = $true
    foreach ($item in $result.Items) {
        $content = $item.Content
        if ($content.Contains([Windows.ApplicationModel.DataTransfer.StandardDataFormats]::Text)) {
            $textTask = $asTaskGeneric.MakeGenericMethod([string]).Invoke($null, @($content.GetTextAsync()))
            $textTask.Wait(-1) | Out-Null
            if (-not $first) { Write-Host "<<<--CLIP_SEP-->>>" }
            Write-Host $textTask.Result
            $first = $false
        }
    }
    """
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True, text=True, timeout=10,
        )
        logger.debug(f"PowerShell exit code: {result.returncode}")
        if result.stderr.strip():
            logger.debug(f"PowerShell stderr: {result.stderr.strip()[:300]}")
        if result.returncode == 0 and result.stdout.strip():
            items = result.stdout.split(DELIM)
            items = [item.strip() for item in items if item.strip()]
            logger.debug(f"Parsed {len(items)} clipboard items via delimiter")
            # Deduplicate while preserving order
            seen = set()
            unique = []
            for item in items:
                key = item[:200]
                if key not in seen:
                    seen.add(key)
                    unique.append(item)
            if len(unique) < len(items):
                logger.debug(f"Deduped {len(items)} -> {len(unique)} items")
            return unique[:MAX_CLIPBOARD_ITEMS]
    except Exception as e:
        logger.warning(f"Clipboard history failed ({e}), falling back to current clipboard")

    current = pyperclip.paste()
    return [current] if current else []


# ── Build combined item list ────────────────────────────────────────────────

def get_all_items() -> tuple[list[str], list[str]]:
    """
    Returns (items, labels) where items are the text content and
    labels describe the source (snippet name or 'clipboard').
    """
    items = []
    labels = []

    # Load snippets first (they're always available)
    snippets = load_snippets()
    for name, text in snippets.items():
        items.append(text)
        labels.append(f"snippet:{name}")

    # Then clipboard history
    clipboard = get_clipboard_history()
    for text in clipboard:
        items.append(text)
        labels.append("clipboard")

    return items, labels


# ── Screenshot ──────────────────────────────────────────────────────────────

def take_screenshot_b64() -> str:
    with mss.mss() as sct:
        shot = sct.grab(sct.monitors[1])
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        img.thumbnail((1280, 720), Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=70)
        return base64.b64encode(buf.getvalue()).decode()


# ── GPT call ────────────────────────────────────────────────────────────────

def pick_best_item(screenshot_b64: str, items: list[str], labels: list[str], run_id: str) -> int:
    numbered_lines = []
    for i, (item, label) in enumerate(zip(items, labels)):
        tag = f" [{label}]" if label != "clipboard" else ""
        numbered_lines.append(f"{i+1}.{tag} {item[:300]}")
    numbered = "\n".join(numbered_lines)

    prompt_text = (
        "Look at this screenshot carefully. The user wants to paste something into the active window.\n\n"
        "STEP 1: Identify the app and what the user is doing (composing email, filling form, writing code, chatting, etc.)\n"
        "STEP 2: Look at the recipient/context clues on screen (email address, page title, URL, etc.)\n"
        "STEP 3: Pick the item that is ACTUAL CONTENT the user would paste — not short notes, not instructions, not IDs.\n\n"
        "RULES:\n"
        "- Items tagged [snippet:...] are the user's saved personal snippets (email, pitch, intro, etc.) — prefer these when they fit\n"
        "- Prefer longer, ready-to-use content over short fragments or commands\n"
        "- If composing an email, pick a full email body/draft, not a subject line or instruction\n"
        "- Match recipient context: if the email is to someone@company.com, prefer content mentioning that company\n"
        "- API keys, response IDs, and raw data are almost never what the user wants to paste\n\n"
        "Here are the available items:\n"
        f"{numbered}\n\n"
        'Respond in JSON: {"index": <number>, "app": "<app on screen>", "context": "<what user is doing>", "reason": "<why this item fits best>"}\n'
        'If nothing is relevant: {"index": 0, "app": "...", "context": "...", "reason": "none relevant"}'
    )

    logger.debug(f"[{run_id}] GPT request prompt:\n{prompt_text}")
    logger.debug(f"[{run_id}] Screenshot size: {len(screenshot_b64)} bytes b64")

    response = client.chat.completions.create(
        model=MODEL,
        max_tokens=150,
        temperature=0,
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "image_url",
                        "image_url": {
                            "url": f"data:image/jpeg;base64,{screenshot_b64}",
                            "detail": "low",
                        },
                    },
                    {
                        "type": "text",
                        "text": prompt_text,
                    },
                ],
            }
        ],
    )

    answer = response.choices[0].message.content.strip()
    usage = response.usage

    logger.debug(f"[{run_id}] GPT raw response: {answer}")
    logger.debug(f"[{run_id}] GPT tokens: prompt={usage.prompt_tokens}, completion={usage.completion_tokens}, total={usage.total_tokens}")

    try:
        parsed = json.loads(answer)
        idx = parsed.get("index", 0)
        app = parsed.get("app", "unknown")
        context = parsed.get("context", "")
        reason = parsed.get("reason", "no reason given")
        logger.info(f"[{run_id}] GPT decision: index={idx}, app=\"{app}\", context=\"{context}\", reason=\"{reason}\"")

        if idx == 0:
            logger.info(f"[{run_id}] GPT says no item is relevant — skipping paste.")
            return -1
        if 1 <= idx <= len(items):
            return idx - 1
    except json.JSONDecodeError:
        logger.warning(f"[{run_id}] Failed to parse JSON, falling back to regex")
        match = re.search(r"\d+", answer)
        if match:
            idx = int(match.group()) - 1
            if 0 <= idx < len(items):
                return idx

    logger.warning(f"[{run_id}] Could not parse GPT answer \"{answer}\", defaulting to item 1")
    return 0


# ── Paste ───────────────────────────────────────────────────────────────────

def paste_item(text: str):
    pyperclip.copy(text)
    time.sleep(0.05)
    pyautogui.hotkey("ctrl", "v")


# ── Main logic ──────────────────────────────────────────────────────────────

def run_smart_paste():
    global run_counter
    run_counter += 1
    run_id = f"run-{run_counter}"

    try:
        logger.info(f"Triggered! [{run_id}]")
        logger.debug(f"[{run_id}] {'='*60}")
        logger.debug(f"[{run_id}] New run started at {datetime.now().isoformat()}")
        t_start = time.perf_counter()

        # Step 1: Screenshot
        logger.info("Taking screenshot...")
        screenshot_b64 = take_screenshot_b64()
        t_screenshot = time.perf_counter()
        logger.debug(f"[{run_id}] Screenshot captured: {len(screenshot_b64)} bytes b64 in {t_screenshot-t_start:.3f}s")

        screenshot_path = os.path.join(LOG_DIR, f"{run_id}_screenshot.jpg")
        with open(screenshot_path, "wb") as f:
            f.write(base64.b64decode(screenshot_b64))
        logger.debug(f"[{run_id}] Screenshot saved to {screenshot_path}")

        # Step 2: Get all items (snippets + clipboard)
        logger.info("Grabbing snippets + clipboard history...")
        items, labels = get_all_items()
        t_clipboard = time.perf_counter()
        logger.debug(f"[{run_id}] Total items: {len(items)} in {t_clipboard-t_screenshot:.3f}s")
        for i, (item, label) in enumerate(zip(items, labels)):
            preview = item[:120].replace("\n", "\\n")
            logger.debug(f"[{run_id}]   [{label}] {i+1}: {preview}")

        if not items:
            logger.warning(f"[{run_id}] No items found.")
            return
        if len(items) == 1:
            logger.info("Only one item — pasting it directly.")
            paste_item(items[0])
            t_end = time.perf_counter()
            logger.info(f"Timing: screenshot={t_screenshot-t_start:.2f}s | items={t_clipboard-t_screenshot:.2f}s | total={t_end-t_start:.2f}s")
            return

        # Step 3: GPT
        logger.info(f"Found {len(items)} items ({sum(1 for l in labels if l.startswith('snippet'))} snippets + {sum(1 for l in labels if l == 'clipboard')} clipboard). Asking {MODEL}...")
        best = pick_best_item(screenshot_b64, items, labels, run_id)
        t_gpt = time.perf_counter()

        if best == -1:
            logger.info(f"No relevant item — skipping paste. gpt={t_gpt-t_clipboard:.2f}s")
            return

        chosen = items[best]
        source = labels[best]
        preview = chosen[:80].replace("\n", "\\n")
        logger.info(f'Picked #{best+1} [{source}]: "{preview}..."')
        logger.debug(f"[{run_id}] Full chosen text ({len(chosen)} chars): {chosen[:500]}")

        # Step 4: Paste
        paste_item(chosen)
        t_end = time.perf_counter()

        timing = f"screenshot={t_screenshot-t_start:.2f}s | items={t_clipboard-t_screenshot:.2f}s | gpt={t_gpt-t_clipboard:.2f}s | total={t_end-t_start:.2f}s"
        logger.info(f"Pasted! {timing}")
        logger.debug(f"[{run_id}] {timing}")
        logger.debug(f"[{run_id}] {'='*60}")

    except Exception as e:
        logger.error(f"[{run_id}] Error: {e}", exc_info=True)


# ── System tray ─────────────────────────────────────────────────────────────

def create_tray_icon():
    """Create system tray icon with menu."""
    import pystray

    # Create a simple icon (green clipboard)
    icon_img = Image.new("RGB", (64, 64), (34, 139, 34))
    # Draw a simple "P" for paste
    from PIL import ImageDraw, ImageFont
    draw = ImageDraw.Draw(icon_img)
    try:
        font = ImageFont.truetype("arial.ttf", 40)
    except Exception:
        font = ImageFont.load_default()
    draw.text((16, 8), "S", fill="white", font=font)

    def on_quit(icon, item):
        logger.info("Quitting from tray...")
        icon.stop()
        os._exit(0)

    def on_open_log(icon, item):
        log_path = os.path.join(LOG_DIR, "smart_paste.log")
        os.startfile(log_path)

    def on_open_snippets(icon, item):
        os.startfile(SNIPPETS_FILE)

    def on_reload_snippets(icon, item):
        snippets = load_snippets()
        logger.info(f"Reloaded {len(snippets)} snippets")

    menu = pystray.Menu(
        pystray.MenuItem(f"Smart Paste ({HOTKEY})", None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Edit Snippets", on_open_snippets),
        pystray.MenuItem("Reload Snippets", on_reload_snippets),
        pystray.MenuItem("View Log", on_open_log),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    )

    icon = pystray.Icon(STARTUP_NAME, icon_img, "Smart Paste", menu)
    return icon


# ── Auto-start (Windows Startup) ───────────────────────────────────────────

def get_startup_shortcut_path():
    startup_dir = os.path.join(os.environ["APPDATA"], "Microsoft", "Windows", "Start Menu", "Programs", "Startup")
    return os.path.join(startup_dir, f"{STARTUP_NAME}.vbs")


def install_startup():
    """Add a VBS wrapper to Windows Startup that runs smart_paste silently."""
    python_exe = sys.executable.replace("python.exe", "pythonw.exe")
    script_path = os.path.abspath(__file__)
    shortcut_path = get_startup_shortcut_path()

    # VBS script runs pythonw silently
    vbs_content = f'''Set WshShell = CreateObject("WScript.Shell")
WshShell.CurrentDirectory = "{APP_DIR}"
WshShell.Run """{python_exe}"" ""{script_path}"" --tray", 0, False
'''
    with open(shortcut_path, "w") as f:
        f.write(vbs_content)

    print(f"Installed to Windows Startup: {shortcut_path}")
    print("Smart Paste will now start automatically when you log in.")


def uninstall_startup():
    """Remove from Windows Startup."""
    shortcut_path = get_startup_shortcut_path()
    if os.path.exists(shortcut_path):
        os.remove(shortcut_path)
        print(f"Removed from Windows Startup: {shortcut_path}")
    else:
        print("Smart Paste is not in Windows Startup.")


# ── Entry point ─────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Smart Paste — Context-aware clipboard paste")
    parser.add_argument("--tray", action="store_true", help="Run in system tray mode (no console)")
    parser.add_argument("--install", action="store_true", help="Add to Windows Startup")
    parser.add_argument("--uninstall", action="store_true", help="Remove from Windows Startup")
    args = parser.parse_args()

    if args.install:
        install_startup()
        return

    if args.uninstall:
        uninstall_startup()
        return

    # Register hotkey
    keyboard.add_hotkey(HOTKEY, lambda: threading.Thread(target=run_smart_paste, daemon=True).start())

    snippets = load_snippets()

    if args.tray:
        # Remove console handler in tray mode
        logger.removeHandler(ch)
        logger.info("Starting in tray mode...")

        icon = create_tray_icon()
        logger.info(f"Smart Paste running — {HOTKEY} | {len(snippets)} snippets loaded")
        icon.run()
    else:
        print("=" * 50)
        print("  Smart Paste — Win+Shift+V")
        print("  Context-aware clipboard paste powered by GPT")
        print("=" * 50)
        print(f"  Model:    {MODEL}")
        print(f"  Snippets: {len(snippets)} loaded ({', '.join(snippets.keys()) if snippets else 'none'})")
        print(f"  Log:      {os.path.join(LOG_DIR, 'smart_paste.log')}")
        print()
        print("  Listening for Win+Shift+V...")
        print("  Press Ctrl+C to quit.")
        print()
        print("  Tips:")
        print("    --tray       Run in system tray (no console)")
        print("    --install    Auto-start on Windows login")
        print("    --uninstall  Remove auto-start")
        print()

        keyboard.wait()


if __name__ == "__main__":
    main()
